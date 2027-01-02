"""render-systemd (golden files) and the server deploy script's flat gate."""

from __future__ import annotations

import json
import os
import pwd
import re
import stat
import subprocess
import tomllib
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from tickr import config as config_module
from tickr.api.schedule import ScheduleSettings
from tickr.backtest.rules.settings import AI_KEY_VARIABLE
from tickr.runtime import __main__ as runtime_main
from tickr.runtime import systemd
from tickr.runtime.__main__ import main
from tickr.types import Position

ROOT = Path(__file__).resolve().parents[2]
GOLDEN = ROOT / "tests" / "golden" / "systemd"
SCRIPT = ROOT / "ops" / "systemd" / "deploy-server.sh"
COMMIT = "0123456789abcdef0123456789abcdef01234567"
# A made-up registry: a real one holds the AWS account id, which never enters the repo.
REGISTRY = "registry.example/tickr-bot"
IMAGE = f"{REGISTRY}:{COMMIT}"
PATHS = systemd.Paths(compose=Path("/srv/tickr/etc/compose.yaml"),
                      config_host=Path("/srv/tickr/etc/bot.toml"),
                      env_file=Path("/run/tickr/env"), data=Path("/srv/tickr/data"),
                      user="tickr", image=IMAGE)
ZONE = "America/New_York"
# The values the golden files were made with: set in the test config, so the golden files do
# not move when the owner edits config/bot.toml.
PINNED = {"preflight_start_local": '"03:30"', "bot_start_local": '"04:00"',
          "watchdog_start_local": '"03:30"', "nightly_fetch_start_local": '"19:00"',
          "launch_weekdays": "[1, 2, 3, 4, 5]", "bot_exit_timeout_seconds": "120",
          "api_memory_limit_mb": "1024",
          "port": "8766", "remote_port": "8767"}


def _pinned(config_path: Path) -> config_module.Config:
    text = config_path.read_text("utf-8")
    for key, value in PINNED.items():
        text, count = re.subn(rf"(?m)^{key} = .*$", f"{key} = {value}", text)
        assert count >= 1, key
    config_path.write_text(text, "utf-8")
    return config_module.load(config_path)


def _compose_text(config_path: Path) -> str:
    """The text of the compose.yaml in the test repo (the server's copy names PATHS.compose)."""
    return (config_path.parents[1] / "ops" / "docker" / "compose.yaml").read_text("utf-8")


def _values(cfg: config_module.Config, paths: systemd.Paths = PATHS) -> dict[str, str]:
    return systemd.values(cfg, paths, ZONE, _compose_text(cfg.root / "config" / "bot.toml"))


def _render(config_path: Path, out: Path, paths: systemd.Paths = PATHS) -> list[Path]:
    cfg = _pinned(config_path)
    return systemd.render_all(cfg, config_path.parents[1] / "ops" / "systemd", out,
                              _values(cfg, paths))


def test_units_match_the_golden_files(config_path, repo, tmp_path):
    written = _render(config_path, tmp_path / "out")
    golden = sorted(p.name for p in GOLDEN.iterdir())
    assert sorted(p.name for p in written) == golden
    for path in written:
        assert path.read_text("utf-8") == (GOLDEN / path.name).read_text("utf-8"), path.name


def test_times_and_ports_come_from_config_only(config_path, repo, tmp_path):
    _pinned(config_path)
    text = config_path.read_text("utf-8")
    text = text.replace('bot_start_local = "04:00"', 'bot_start_local = "04:15"')
    text = text.replace("remote_port = 8767", "remote_port = 9999")
    config_path.write_text(text, "utf-8")
    cfg = config_module.load(config_path)
    out = tmp_path / "out"
    systemd.render_all(cfg, repo / "ops" / "systemd", out, _values(cfg))
    assert "OnCalendar=Mon,Tue,Wed,Thu,Fri *-*-* 04:15:00 America/New_York" in (
        out / "tickr-bot.timer").read_text("utf-8")
    assert (out / "ports.env").read_text("utf-8") == (
        "TICKR_API_PORT=8766\nTICKR_API_REMOTE_PORT=9999\n")


def test_templates_hold_no_clock_time(repo):
    for template in (repo / "ops" / "systemd").glob("*.template"):
        assert not re.search(r"\b\d{1,2}:\d{2}\b", template.read_text("utf-8")), template.name


def test_every_job_requires_the_secrets_unit_and_holds_no_value(config_path, repo, tmp_path):
    out = tmp_path / "out"
    _render(config_path, out)
    for job in ("chart-feed", "backtest-ai", "preflight", "bot", "watchdog", "nightly-fetch"):
        text = (out / f"tickr-{job}.service").read_text("utf-8")
        assert "Requires=docker.service tickr-secrets.service\n" in text
        assert "After=docker.service tickr-secrets.service\n" in text
        assert "Environment=TICKR_ENV_FILE_HOST=/run/tickr/env\n" in text
    api = (out / "tickr-api.service").read_text("utf-8")
    # The API holds no credential: it does not wait for the secrets unit. It still names the env
    # file's path: compose interpolates the whole file.
    assert "tickr-secrets.service" not in api
    assert "Environment=TICKR_ENV_FILE_HOST=/run/tickr/env\n" in api


def _service_block(repo: Path, name: str) -> str:
    text = (repo / "ops" / "docker" / "compose.yaml").read_text("utf-8")
    block = re.search(rf"(?ms)^  {name}:\n(.*?)(?=^  [a-z][a-z-]*:\n|\Z)", text)
    assert block is not None
    return block.group(1)


def test_the_api_gets_no_env_file_and_cannot_see_any_token_folder(repo):
    # The API is internet-facing: a process that took it over must find no Webull credential and
    # no token to sign a request with. The chart feed holds both and listens on no port.
    api = _service_block(repo, "api")
    assert "with-env" not in api and "/run/tickr/env" not in api
    assert "TICKR_ENV_FILE" not in api and "TICKR_ENV_ONLY" not in api
    assert ("      - type: tmpfs\n"
            "        target: /app/data/${TICKR_TOKEN_DIR:?run render-systemd and load its "
            "limits.env}\n"
            "        read_only: true\n"
            "      - type: tmpfs\n"
            "        target: /app/data/${TICKR_OTHER_TOKEN_DIR:?run render-systemd and load its "
            "limits.env}\n"
            "        read_only: true\n") in api
    feed = _service_block(repo, "chart-feed")
    assert '"tickr.chartfeed"' in feed and "ports:" not in feed
    assert ("TICKR_ENV_ONLY: ${TICKR_CHART_FEED_ENV_VARIABLES?run render-systemd and load its "
            "limits.env}\n") in feed
    assert "TICKR_ENV_FILE: /run/tickr/env\n" in feed
    # The nightly fetch reads Massive only: it gets the Massive key and no broker credential.
    nightly = _service_block(repo, "nightly-fetch")
    assert ("TICKR_ENV_ONLY: ${TICKR_NIGHTLY_ENV_VARIABLES?run render-systemd and load its "
            "limits.env}\n") in nightly
    assert "TICKR_ENV_FILE: /run/tickr/env\n" in nightly
    # Out of host memory, the kernel ends this job, never the bot.
    assert "    oom_score_adj: 1000\n" in nightly
    assert "oom_score_adj" not in _service_block(repo, "bot")


def test_the_backtests_ai_gets_its_key_and_its_folder_only(repo):
    block = _service_block(repo, "backtest-ai")
    assert "ports:" not in block and '"rules-assistant"' in block
    assert f"      TICKR_ENV_ONLY: {AI_KEY_VARIABLE}\n" in block
    folder = "${TICKR_BACKTEST_DIR:?run render-systemd and load its limits.env}"
    assert [line.strip() for line in block.splitlines() if "target:" in line] == [
        "target: /app/config/bot.toml", f"target: /app/data/{folder}", "target: /run/tickr/env"]
    assert f"limits.env}}/{folder}\n" in block and "    oom_score_adj: 1000\n" in block
    assert '".[webull,assistant]"' in (ROOT / "Dockerfile").read_text("utf-8")


def _with_backtest_dir(config_path: Path, name: str) -> config_module.Config:
    _pinned(config_path)
    text, count = re.subn(r"(?m)^backtest_dir = .*$", f'backtest_dir = "{name}"',
                          config_path.read_text("utf-8"))
    assert count == 1
    config_path.write_text(text, "utf-8")
    return config_module.load(config_path)


def test_the_backtests_ai_mounts_the_folder_the_config_names(config_path):
    values = systemd.compose_values(_with_backtest_dir(config_path, "other-days"),
                                    "/srv/tickr/data", IMAGE)
    assert values["TICKR_BACKTEST_DIR"] == "other-days"


@pytest.mark.parametrize("name", ["a/b", ".", "..", "webull-token-sandbox",
                                  "webull-token-production", "commands", "control", "models",
                                  "model_ticks", "chart-feed", "backups", "logs", "decisions",
                                  "capture", "lab-replay", "api-settled", "massive"])
def test_a_backtest_folder_its_ai_must_not_mount_is_refused(config_path, name):
    cfg = _with_backtest_dir(config_path, name)
    with pytest.raises(config_module.ConfigError, match="backtest_dir"):
        systemd.compose_values(cfg, "/srv/tickr/data", IMAGE)


@pytest.mark.parametrize("name, key", [
    ("webull-token-sandbox", "[brokers.webull.sandbox] token_dir"),
    ("massive", "[massive] history_dir"), ("authorization", "[environments.production]")])
def test_the_refusal_names_the_key_as_bot_toml_does(config_path, name, key):
    with pytest.raises(config_module.ConfigError, match=re.escape(key)):
        systemd.compose_values(_with_backtest_dir(config_path, name), "/srv/tickr/data", IMAGE)


def _with_commands_dir(config_path: Path, value: str) -> config_module.Config:
    cfg = _pinned(config_path)
    return replace(cfg, api=replace(cfg.api, commands_dir=value))


@pytest.mark.parametrize("value", ["", "."])
def test_a_commands_folder_without_a_name_is_not_the_backtests(config_path, value):
    values = systemd.compose_values(_with_commands_dir(config_path, value),
                                    "/srv/tickr/data", IMAGE)
    assert values["TICKR_BACKTEST_DIR"] == "backtest"


@pytest.mark.parametrize("value", ["./backtest", "backtest/requests"])
def test_a_folder_inside_the_backtests_is_refused_by_its_key(config_path, value):
    with pytest.raises(config_module.ConfigError, match=r"\[api\] commands_dir"):
        systemd.compose_values(_with_commands_dir(config_path, value), "/srv/tickr/data", IMAGE)


def test_the_chart_feed_reads_the_chart_keys_only_when_charts_are_on(config_path, repo,
                                                                     tmp_path):
    cfg = _pinned(config_path)
    env = cfg.connection
    values = systemd.compose_values(cfg, "/srv/tickr/data", IMAGE)
    assert cfg.chart.massive_enabled
    assert values["TICKR_CHART_FEED_ENV_VARIABLES"] == cfg.massive.api_key_variable
    assert values["TICKR_TOKEN_DIR"] == env.token_dir
    others = [e.token_dir for n, e in cfg.webull_connections.items()
              if n != cfg.run.environment]
    assert [values["TICKR_OTHER_TOKEN_DIR"]] == others
    text = config_path.read_text("utf-8")
    text, count = re.subn(r"(?m)^massive_enabled = true", "massive_enabled = false", text)
    assert count == 1
    config_path.write_text(text, "utf-8")
    off = systemd.compose_values(config_module.load(config_path), "/srv/tickr/data", IMAGE)
    assert off["TICKR_CHART_FEED_ENV_VARIABLES"] == ""


@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize("token_dir", ["../outside", "a/b", "."])
def test_a_token_folder_the_mask_cannot_cover_exactly_is_refused(config_path, token_dir, active):
    cfg = _pinned(config_path)
    text = config_path.read_text("utf-8")
    env = cfg.connection if active else next(
        e for n, e in cfg.webull_connections.items() if n != cfg.run.environment)
    old = f'token_dir = "{env.token_dir}"'
    assert old in text
    config_path.write_text(text.replace(old, f'token_dir = "{token_dir}"'), "utf-8")
    with pytest.raises(config_module.ConfigError, match="token_dir"):
        systemd.compose_values(config_module.load(config_path), "/srv/tickr/data", IMAGE)


def test_token_folders_shared_between_environments_are_refused(config_path):
    cfg = _pinned(config_path)
    other = next(e for n, e in cfg.webull_connections.items() if n != cfg.run.environment)
    text = config_path.read_text("utf-8")
    old = f'token_dir = "{other.token_dir}"'
    assert old in text
    config_path.write_text(text.replace(old, f'token_dir = "{cfg.connection.token_dir}"'),
                           "utf-8")
    with pytest.raises(config_module.ConfigError, match="must differ"):
        systemd.compose_values(config_module.load(config_path), "/srv/tickr/data", IMAGE)


ENTRYPOINT = ROOT / "ops" / "docker" / "entrypoint.sh"
SHOW = 'for n in KEY SECRET ACCOUNT; do eval "v=\\${$n-unset}"; printf "%s=%s;" "$n" "$v"; done'


def _entrypoint(tmp_path: Path, **values: str) -> subprocess.CompletedProcess:
    # Made-up values in a file of the test's own; only named variables reach the shell.
    env_file = tmp_path / "env"
    env_file.write_text('KEY=k\nSECRET="s 1"\nACCOUNT=a\nname=ACCOUNT\necho out\n', "utf-8")
    env = {"PATH": "/usr/bin:/bin", "TICKR_ENV_FILE": str(env_file), **values}
    return subprocess.run(["sh", str(ENTRYPOINT), "sh", "-c", SHOW], capture_output=True,
                          text=True, check=False, env=env)


def test_the_entrypoint_loads_only_the_named_variables(tmp_path):
    done = _entrypoint(tmp_path, TICKR_ENV_ONLY="KEY,SECRET")
    assert (done.returncode, done.stdout, done.stderr) == (
        0, "KEY=k;SECRET=s 1;ACCOUNT=unset;", "")
    done = _entrypoint(tmp_path, TICKR_ENV_ONLY="")
    assert (done.returncode, done.stdout) == (0, "KEY=unset;SECRET=unset;ACCOUNT=unset;")
    # Without TICKR_ENV_ONLY (the jobs) the whole file is sourced, its own output included.
    done = _entrypoint(tmp_path)
    assert (done.returncode, done.stdout) == (0, "out\nKEY=k;SECRET=s 1;ACCOUNT=a;")


@pytest.mark.parametrize("names", ["KEY,BAD-NAME", "$(id)", "1KEY", "*"])
def test_the_entrypoint_refuses_a_name_that_is_not_a_variable_name(tmp_path, names):
    done = _entrypoint(tmp_path, TICKR_ENV_ONLY=names)
    assert done.returncode == 2 and done.stdout == ""
    assert "not a variable name" in done.stderr


def test_every_compose_unit_sets_every_variable_compose_requires(config_path, repo, tmp_path):
    # 2026-11-27 cutover: tickr-api.service lacked TICKR_ENV_FILE_HOST and `up -d api` refused
    # on the server ("required variable ... is missing a value"), because compose interpolates
    # every service, not only the one it starts. CI's compose check sets all of them globally.
    out = tmp_path / "out"
    _render(config_path, out)
    required = set(re.findall(r"\$\{(\w+):?\?", (repo / "ops" / "docker" / "compose.yaml")
                              .read_text("utf-8")))
    assert {"TICKR_IMAGE", "TICKR_ENV_FILE_HOST", "TICKR_CONFIG_HOST"} <= required
    limits = set(re.findall(r"(?m)^(\w+)=", (out / "limits.env").read_text("utf-8")))
    units = [u for u in out.glob("tickr-*.service") if "docker compose" in u.read_text("utf-8")]
    assert {u.name for u in units} >= {"tickr-api.service", "tickr-bot.service",
                                       "tickr-preflight.service", "tickr-watchdog.service"}
    for unit in units:
        text = unit.read_text("utf-8")
        names = set(re.findall(r"(?m)^Environment=(\w+)=", text))
        if re.search(r"(?m)^EnvironmentFile=.*limits\.env$", text):
            names |= limits
        assert required <= names, (unit.name, sorted(required - names))


@pytest.mark.parametrize("field,value", [
    ("compose", "/srv/with space/compose.yaml"), ("compose", "/srv/a$b/compose.yaml"),
    ("config_host", "/srv/a%h"), ("env_file", '/srv/"q"'), ("user", "a b"),
    ("compose", "relative/compose.yaml"),
    ("data", "relative/data"), ("data", "/srv/da ta"), ("image", "tickr-bot"),
    ("image", "registry.example/tickr-bot:a b"), ("image", "Registry/tickr-bot:x"),
    ("image", "registry.example/tickr-bot@sha256:00")])
def test_unsafe_or_relative_values_are_refused(config_path, repo, field, value):
    cfg = _pinned(config_path)
    bad = systemd.Paths(**{**vars(PATHS),
                           field: value if field in ("user", "image") else Path(value)})
    with pytest.raises(config_module.ConfigError):
        _values(cfg, bad)


def test_unknown_zone_is_refused(config_path, repo):
    with pytest.raises(config_module.ConfigError):
        systemd.values(_pinned(config_path), PATHS, "Mars/Base", _compose_text(config_path))


def test_a_bad_schedule_is_refused(config_path, repo):
    _pinned(config_path)
    text = config_path.read_text("utf-8").replace('bot_start_local = "04:00"',
                                                  'bot_start_local = "25:00"')
    config_path.write_text(text, "utf-8")
    cfg = config_module.load(config_path)
    with pytest.raises(config_module.ConfigError):
        _values(cfg)


def test_render_systemd_command(config_path, repo, tmp_path, capsys):
    out = tmp_path / "units"
    compose = repo / "ops" / "docker" / "compose.yaml"
    assert main(["--config", str(config_path), "render-systemd", "--image", IMAGE,
                 "--compose", str(compose), "--out", str(out)]) == 0
    assert sorted(p.name for p in out.iterdir()) == sorted(p.name for p in GOLDEN.iterdir())
    bot = (out / "tickr-bot.service").read_text("utf-8")
    assert "Environment=TICKR_CONFIG_HOST=/srv/tickr/etc/bot.toml" in bot
    # The units run the compose file named by --compose, never a clone's ops/docker.
    lock = "/srv/tickr/data/control/" + systemd.COMPOSE_LOCK
    assert (f"ExecStart=/usr/bin/flock {lock} /usr/bin/docker compose -f {compose} "
            "--profile jobs up -d bot\n") in bot
    assert f"TICKR_IMAGE={IMAGE}\n" in (out / "limits.env").read_text("utf-8")
    # The timers run in [session] timezone, the zone GET /status `schedule` reads
    # (api/schedule.py): one source, no zone of the command's own.
    cfg = config_module.load(config_path)
    plan = ScheduleSettings.from_config(cfg)
    start = f"{plan.bot_start.hour:02d}:{plan.bot_start.minute:02d}:00"
    timer = (out / "tickr-bot.timer").read_text("utf-8")
    assert f"OnCalendar=Mon,Tue,Wed,Thu,Fri *-*-* {start} {plan.timezone}\n" in timer


def test_render_systemd_refuses_a_missing_compose_file(config_path, repo, tmp_path, capsys):
    out = tmp_path / "units"
    code = main(["--config", str(config_path), "render-systemd", "--image", IMAGE,
                 "--compose", str(tmp_path / "no-compose.yaml"), "--out", str(out)])
    assert code == int(runtime_main.ExitCode.CONFIG_INVALID)
    assert "cannot read the compose file" in capsys.readouterr().err
    assert not out.exists()


def test_no_unit_needs_a_clone(config_path, repo, tmp_path):
    out = tmp_path / "out"
    _render(config_path, out)
    for unit in out.iterdir():
        text = unit.read_text("utf-8")
        assert "WorkingDirectory=" not in text and "ops/docker" not in text, unit.name
        assert "/srv/tickr/repo" not in text, unit.name
    for job in ("api", "preflight", "bot", "watchdog", "nightly-fetch", "bot-restart"):
        assert "docker compose -f /srv/tickr/etc/compose.yaml " in (
            out / f"tickr-{job}.service").read_text("utf-8"), job


def test_render_systemd_has_no_default_image(config_path, repo, tmp_path, capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["--config", str(config_path), "render-systemd", "--out", str(tmp_path / "units")])
    assert exit_info.value.code == 2 and "--image" in capsys.readouterr().err
    assert not (tmp_path / "units").exists()


class _Broker:
    def __init__(self, positions=(), orders=()):
        self._positions, self._orders = positions, orders

    def positions(self):
        return list(self._positions)

    def open_orders(self):
        return list(self._orders)


def _require(config_path, monkeypatch, broker, capsys, open_trades=0):
    monkeypatch.setattr(runtime_main, "FLAT_BROKER", lambda cfg, pending: broker)
    monkeypatch.setattr(runtime_main.watchdog, "open_trades", lambda database: open_trades)
    code = main(["--config", str(config_path), "require-flat"])
    row = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    return code, row


def test_require_flat_passes_only_when_everything_is_flat(config_path, monkeypatch, capsys):
    code, row = _require(config_path, monkeypatch, _Broker(), capsys)
    assert code == 0 and row["flat"] is True and row["broker_read"] is True


@pytest.mark.parametrize("broker,trades,cause", [
    (_Broker(positions=[Position("ABCD", Decimal("10"), None)]), 0, "positions ['ABCD']"),
    (_Broker(), 1, "1 open trade"),
])
def test_require_flat_refuses_when_not_flat(config_path, monkeypatch, capsys, broker, trades,
                                            cause):
    code, row = _require(config_path, monkeypatch, broker, capsys, open_trades=trades)
    assert code == 1 and row["flat"] is False and cause in row["cause"]


def test_require_flat_refuses_when_the_read_fails(config_path, monkeypatch, capsys):
    class Broken(_Broker):
        def positions(self):
            raise OSError("down")

    code, row = _require(config_path, monkeypatch, Broken(), capsys)
    assert code == 1 and "broker read failed" in row["cause"]


def _fake_server(tmp_path: Path, flat: bool) -> tuple[Path, Path, Path, Path]:
    """A server with no clone: a docker that runs only the release image (`docker run --pull
    never`: render-systemd writes into the folder mounted at /out, require-flat answers `flat`),
    a systemctl that only logs, the units folder and the etc folder with the copied bot.toml and
    compose.yaml."""
    # The fake docker: `image inspect REF` succeeds only for the images in PRESENT (default: the
    # release image of COMMIT); any other command but `run --pull never ... IMAGE ...` fails;
    # `--entrypoint id IMAGE -u|-g` answers IMAGE_UID/IMAGE_GID (default: the data folder's
    # owner, this test's own ids; ID_FAILS makes it fail), `--entrypoint cat` prints the image's
    # compose.yaml (IMAGE_COMPOSE, default the etc copy), render-systemd writes the units of
    # the --data and --image it is given (RENDER_IMAGE overrides the image), require-flat
    # answers the flat result, migrate-database succeeds only under the compose lock with no bot
    # container (MIGRATE_FAILS makes it fail). The bot container is the file bot-container
    # ("STATE IMAGE").
    # `compose ... -p tickr --profile jobs ps --status running -q bot` prints an id when its
    # state is running (PS_FAILS makes it fail); `... rm -f bot` (no -s) models compose's Remove
    # (pkg/compose/remove.go): it is removed unless its state is running (RM_FAILS makes it
    # fail). Both fail unless the compose lock is held, the paths compose interpolates are set
    # and --env-file names a limits.env of the release image. Every call is logged.
    docker = tmp_path / "docker"
    docker.write_text(
        f'#!/bin/sh\necho "$@" >> {tmp_path}/docker.log\n'
        'if [ "$1 $2" = "image inspect" ]; then\n'
        f'  for ref in ${{PRESENT-{IMAGE}}}; do [ "$ref" = "$3" ] && exit 0; done; exit 1\nfi\n'
        'if [ "$1" = compose ]; then\n'
        '  case " $* " in *" -s "*|*" --stop "*) exit 1 ;; esac\n'
        '  [ -n "${TICKR_CONFIG_HOST:-}" ] && [ -n "${TICKR_ENV_FILE_HOST:-}" ] || exit 1\n'
        f'  ! flock -n {tmp_path}/data/control/compose.lock true || exit 1\n'
        f'  grep -qxF "TICKR_IMAGE={IMAGE}" "$3" || exit 1\n'
        f'  ctr={tmp_path}/bot-container; state=\n'
        '  [ -f "$ctr" ] && state=$(cut -d" " -f1 "$ctr")\n'
        '  case "$*" in\n'
        '    *" -p tickr --profile jobs ps --status running -q bot")\n'
        '      [ -z "${PS_FAILS:-}" ] || exit 1\n'
        '      [ "$state" != running ] || echo 0123abcd ;;\n'
        '    *" -p tickr --profile jobs rm -f bot")\n'
        '      [ -z "${RM_FAILS:-}" ] || exit 1\n'
        '      [ -z "$state" ] || [ "$state" = running ] || rm -f "$ctr" ;;\n'
        f'    *" -p tickr --profile jobs ps --status running -q watchdog")\n'
        '      [ -z "${WATCHDOG_PS_FAILS:-}" ] || exit 1\n'
        f'      [ ! -f {tmp_path}/watchdog-image ] \\\n'
        '        || [ -z "${WATCHDOG_PS2_FAILS:-}" ] || exit 1\n'
        f'      grep -qx running {tmp_path}/watchdog-container 2>/dev/null && echo 4567cdef ;;\n'
        f'    *" -p tickr --profile jobs up -d watchdog")\n'
        '      [ -z "${WATCHDOG_UP_FAILS:-}" ] || exit 1\n'
        f'      grep -qx running {tmp_path}/watchdog-container || exit 1\n'
        f'      grep -m1 "^TICKR_IMAGE=" "$3" > {tmp_path}/watchdog-image\n'
        '      [ -z "${WATCHDOG_GONE_AFTER_UP:-}" ] \\\n'
        f'        || echo exited > {tmp_path}/watchdog-container ;;\n'
        '    *) exit 1 ;;\n'
        '  esac\n'
        '  exit 0\n'
        'fi\n'
        'if [ "$1 $2 $3 $4" = "inspect -f {{.HostConfig.RestartPolicy.Name}} 4567cdef" ]; then\n'
        '  [ -z "${WATCHDOG_INSPECT_FAILS:-}" ] || exit 1\n'
        '  echo "${WATCHDOG_POLICY-unless-stopped}"; exit 0\n'
        'fi\n'
        '[ "$1" = run ] || exit 1\n'
        'case " $* " in *" --pull never "*) ;; *) exit 1 ;; esac\n'
        f'case " $* " in *" {IMAGE} "*) ;; *) exit 1 ;; esac\n'
        'out=; data=; image=; prev=\n'
        'for arg in "$@"; do\n'
        '  case "$prev" in\n'
        '    --mount) case "$arg" in *,target=/out)\n'
        '      out=${arg#*source=}; out=${out%,target=/out} ;; esac ;;\n'
        '    --data) data=$arg ;;\n'
        '    --image) image=$arg ;;\n'
        '  esac\n'
        '  prev=$arg\n'
        'done\n'
        'case "$*" in\n'
        f'  *"--entrypoint id {IMAGE} -u")\n'
        f'    [ -z "${{ID_FAILS:-}}" ] || exit 1; echo "${{IMAGE_UID:-{os.getuid()}}}" ;;\n'
        f'  *"--entrypoint id {IMAGE} -g")\n'
        f'    [ -z "${{ID_FAILS:-}}" ] || exit 1; echo "${{IMAGE_GID:-{os.getgid()}}}" ;;\n'
        f'  *"--entrypoint cat {IMAGE} /app/ops/docker/compose.yaml")\n'
        f'    cat "${{IMAGE_COMPOSE:-{tmp_path}/etc/compose.yaml}}" ;;\n'
        f'  *"--entrypoint python {IMAGE} -m tickr.serverconfig "*)\n'
        '    [ -z "${OWN_FAILS:-}" ] || exit 1; echo "# the server\'s copy" ;;\n'
        '  *" render-systemd "*)\n'
        '    [ -d "$out" ] || exit 1\n'
        '    : > "$out/tickr-bot.service"; : > "$out/tickr-bot.timer"\n'
        '    echo "PathExists=$data/control/restart-request" > "$out/tickr-bot-restart.path"\n'
        '    echo "PathExists=$data/control/start-request" > "$out/tickr-bot-start.path"\n'
        '    : > "$out/ports.env"\n'
        '    printf "TICKR_BOT_EXIT_TIMEOUT=1\\nTICKR_TOKEN_DIR=%s\\nTICKR_OTHER_TOKEN_DIR=%s\\n'
        'TICKR_BACKTEST_DIR=%s\\nTICKR_IMAGE=%s\\n" '
        '"${ACTIVE_TOKEN_DIR-token-a}" "${OTHER_TOKEN_DIR-token-b}" "${BACKTEST_DIR-past}" \\\n'
        '      "${RENDER_IMAGE:-$image}" > "$out/limits.env"\n'
        '    [ -z "${KEY_FILE:-}" ] || printf "TICKR_KEY_FILES=%s\\nTICKR_KEY_NAMES=A,B\\n" '
        '"$KEY_FILE" >> "$out/limits.env"\n'
        '    [ -z "${KEY_FILE:-}" ] || for name in state socket handover report; do\n'
        '      echo "TICKR_KEYS_$(echo $name | tr a-z A-Z)=/k/$name" >> "$out/limits.env"\n'
        '    done ;;\n'
        f'  *" require-flat") exit {0 if flat else 1} ;;\n'
        '  *" migrate-database")\n'
        '    [ -z "${MIGRATE_FAILS:-}" ] || exit 1\n'
        f'    ! flock -n {tmp_path}/data/control/compose.lock true || exit 1\n'
        f'    [ ! -f {tmp_path}/bot-container ] || exit 1 ;;\n'
        '  *) exit 1 ;;\nesac\n', "utf-8")
    mounted = tmp_path / "mountpoint"
    mounted.write_text('#!/bin/sh\n[ "$1" = -q ] && [ ! -e "$2/.not-mounted" ]\n', "utf-8")
    systemctl = tmp_path / "systemctl"
    # `is-enabled tickr-watchdog.service` answers enabled (WATCHDOG_DISABLED: disabled).
    systemctl.write_text(
        f'#!/bin/sh\necho "$@" >> {tmp_path}/systemctl.log\n'
        f'[ ! -e {tmp_path}/deploying ] || echo "$1" >> {tmp_path}/held.log\n'
        '[ "$1" != "${SYSTEMCTL_FAILS:-}" ] || exit 1\n'
        '[ "$1" != "${SIGNALLED_AT:-}" ] || kill -s "$SIGNAL" "$PPID"\n'
        # `show`: systemd checked the start conditions of every unit at 5, and of the units in
        # CHECKED again once the timers were reloaded; those in SKIPPED did not meet them.
        # SHOW_FAILS: which `show` fails (before or after the reload, or the ConditionResult one).
        'if [ "$1" = show ]; then\n'
        f'  [ -e {tmp_path}/held.log ] && when=after || when=before\n'
        '  [ "$when" != "${SHOW_FAILS:-}" ] || exit 1\n'
        '  case "$*" in *"${SHOW_FAILS:-none}"*) exit 1 ;; esac\n'
        '  for unit; do :; done\n'
        '  case "$*" in *ConditionResult*)\n'
        '    case " ${SKIPPED:-} " in *" $unit "*) echo no ;; *) echo yes ;; esac ;;\n'
        '  *) case " ${CHECKED:-} " in\n'
        f'    *" $unit "*) [ -e {tmp_path}/held.log ] && echo 9 || echo 5 ;; *) echo 5 ;;\n'
        '    esac ;;\n'
        '  esac\nfi\n'
        'if [ "$*" = "is-enabled tickr-watchdog.service" ]; then\n'
        '  [ -z "${WATCHDOG_DISABLED:-}" ] || { echo disabled; exit 1; }; echo enabled\n'
        'fi\n', "utf-8")
    for script in (docker, systemctl, mounted):
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
    units, etc = tmp_path / "units", tmp_path / "etc"
    units.mkdir()
    etc.mkdir()
    (etc / "bot.toml").write_text("# the server's copy\n", "utf-8")
    (etc / "compose.yaml").write_text("name: tickr\n", "utf-8")
    # As on the server: the folder is the service user's only, its files read-only to others.
    etc.chmod(0o700)
    for name in ("bot.toml", "compose.yaml"):
        (etc / name).chmod(0o644)
    (tmp_path / "registry.env").write_text(f"TICKR_IMAGE_REPOSITORY={REGISTRY}\n", "utf-8")
    if not (tmp_path / "aws.env").exists():  # the first server's; `_on_server` wrote another's
        (tmp_path / "aws.env").write_text("AWS_DEFAULT_REGION=us-east-1\n", "utf-8")
    return docker, systemctl, units, etc


def _script_env(units: Path, systemctl: Path, docker: Path, **extra: str) -> dict[str, str]:
    return {"PATH": "/usr/bin:/bin", "TICKR_UNITS_DIR": str(units),
            "TICKR_SYSTEMCTL": str(systemctl), "TICKR_DOCKER": str(docker),
            "TICKR_MOUNTPOINT": str(docker.parent / "mountpoint"),
            "TICKR_DEPLOY_HOLD": str(docker.parent / "deploying"),
            "TICKR_REGISTRY_FILE": str(docker.parent / "registry.env"),
            "TICKR_AWS_FILE": str(docker.parent / "aws.env"),
            "TICKR_SERVICE_USER": pwd.getpwuid(os.getuid()).pw_name, **extra}


def _deploy(tmp_path: Path, flat: bool, commit: str = COMMIT, registry: str | None = None,
            no_registry: bool = False, **extra: str) -> subprocess.CompletedProcess:
    docker, systemctl, units, etc = _fake_server(tmp_path, flat)
    if registry is not None:
        (tmp_path / "registry.env").write_text(registry, "utf-8")
    if no_registry:
        (tmp_path / "registry.env").unlink()
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    return subprocess.run(
        [str(SCRIPT), commit, str(etc), str(data)], capture_output=True, text=True,
        env=_script_env(units, systemctl, docker, **extra), check=False)


COPIED = ["bot.toml", "compose.yaml"]  # the host files in ETC_DIR before any deploy


def _nothing_changed(tmp_path: Path) -> None:
    assert list((tmp_path / "units").iterdir()) == []
    assert sorted(p.name for p in (tmp_path / "etc").iterdir()) == COPIED
    assert not (tmp_path / "systemctl.log").exists()
    assert not (tmp_path / "data" / "control").exists()


@pytest.mark.parametrize("make", [None, "file", "link"])
def test_deploy_script_refuses_and_never_creates_a_missing_data_folder(tmp_path, make):
    data = tmp_path / "data"
    if make == "file":
        data.write_text("", "utf-8")
    elif make == "link":
        (tmp_path / "elsewhere").mkdir()
        data.symlink_to(tmp_path / "elsewhere")
    docker, systemctl, units, etc = _fake_server(tmp_path, True)
    done = subprocess.run(
        [str(SCRIPT), COMMIT, str(etc), str(data)], capture_output=True, text=True,
        env=_script_env(units, systemctl, docker), check=False)
    assert done.returncode == 1 and "refused: data-missing" in done.stderr
    assert list(units.iterdir()) == [] and sorted(p.name for p in etc.iterdir()) == COPIED
    assert not (tmp_path / "systemctl.log").exists()
    assert make is not None or not data.exists()
    assert not (tmp_path / "elsewhere" / "control").exists()


def _other_user() -> str:
    """A real account of this machine that is not the one running the tests."""
    return next(p.pw_name for p in pwd.getpwall() if p.pw_uid != os.getuid())


def _deploy_etc(tmp_path: Path, change, **extra: str) -> subprocess.CompletedProcess:
    """Deploy after `change(etc)` altered the etc folder made by the fake server."""
    docker, systemctl, units, etc = _fake_server(tmp_path, True)
    change(etc)
    (tmp_path / "data").mkdir()
    return subprocess.run(
        [str(SCRIPT), COMMIT, str(etc), str(tmp_path / "data")], capture_output=True,
        text=True, check=False, env=_script_env(units, systemctl, docker, **extra))


@pytest.mark.parametrize("mode", [0o755, 0o750, 0o711, 0o701, 0o770, 0o500, 0o1700])
def test_deploy_script_refuses_an_etc_folder_that_is_not_mode_700(tmp_path, mode):
    done = _deploy_etc(tmp_path, lambda etc: etc.chmod(mode))
    assert done.returncode == 1 and "refused: etc-dir-unsafe" in done.stderr
    etc = tmp_path / "etc"
    assert stat.S_IMODE(etc.stat().st_mode) == mode  # never fixed by the script
    etc.chmod(0o700)
    _nothing_changed(tmp_path)


@pytest.mark.parametrize("name", ["bot.toml", "compose.yaml"])
@pytest.mark.parametrize("mode", [0o664, 0o666, 0o600, 0o640, 0o444, 0o755, 0o2644])
def test_deploy_script_refuses_an_etc_file_that_is_not_mode_644(tmp_path, name, mode):
    done = _deploy_etc(tmp_path, lambda etc: (etc / name).chmod(mode))
    assert done.returncode == 1 and "refused: etc-file-unsafe" in done.stderr
    assert name in done.stderr
    assert stat.S_IMODE((tmp_path / "etc" / name).stat().st_mode) == mode  # never fixed
    _nothing_changed(tmp_path)


@pytest.mark.parametrize("name", ["bot.toml", "compose.yaml"])
def test_deploy_script_refuses_an_etc_file_that_is_a_link(tmp_path, name):
    def link(etc: Path) -> None:
        target = tmp_path / f"real-{name}"
        target.write_text((etc / name).read_text("utf-8"), "utf-8")
        target.chmod(0o644)
        (etc / name).unlink()
        (etc / name).symlink_to(target)
    done = _deploy_etc(tmp_path, link)
    assert done.returncode == 1 and "refused: etc-file-unsafe" in done.stderr
    assert list((tmp_path / "units").iterdir()) == []
    assert not (tmp_path / "systemctl.log").exists()


def test_deploy_script_refuses_an_etc_folder_that_is_a_link(tmp_path):
    docker, systemctl, units, etc = _fake_server(tmp_path, True)
    real = tmp_path / "real-etc"
    etc.rename(real)
    etc.symlink_to(real)
    (tmp_path / "data").mkdir()
    done = subprocess.run(
        [str(SCRIPT), COMMIT, str(etc), str(tmp_path / "data")], capture_output=True,
        text=True, check=False, env=_script_env(units, systemctl, docker))
    assert done.returncode == 1 and "refused: etc-dir-unsafe" in done.stderr
    assert list(units.iterdir()) == [] and not (tmp_path / "systemctl.log").exists()


def test_deploy_script_refuses_an_etc_folder_owned_by_another_user(tmp_path):
    # The folder and files are this test's user's, the service user is another account.
    done = _deploy_etc(tmp_path, lambda etc: None, TICKR_SERVICE_USER=_other_user())
    assert done.returncode == 1 and "refused: etc-dir-unsafe" in done.stderr
    _nothing_changed(tmp_path)


@pytest.mark.parametrize("name", ["bot.toml", "compose.yaml"])
def test_deploy_script_refuses_an_etc_file_owned_by_another_user(tmp_path, name):
    if os.getuid() != 0:
        pytest.skip("giving a file to another account needs root")
    other = pwd.getpwnam(_other_user())
    done = _deploy_etc(tmp_path, lambda etc: os.chown(etc / name, other.pw_uid, other.pw_gid))
    assert done.returncode == 1 and "refused: etc-file-unsafe" in done.stderr
    _nothing_changed(tmp_path)


def test_deploy_script_refuses_an_unknown_service_user(tmp_path):
    done = _deploy_etc(tmp_path, lambda etc: None, TICKR_SERVICE_USER="tickr-no-such-user")
    assert done.returncode == 1 and "refused: service-user-unknown" in done.stderr
    _nothing_changed(tmp_path)


def test_deploy_script_refuses_when_the_data_disk_is_not_mounted(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / ".not-mounted").touch()
    done = _deploy(tmp_path, flat=True)
    assert done.returncode == 1 and "refused: data-not-mounted" in done.stderr
    _nothing_changed(tmp_path)


@pytest.mark.parametrize("extra", [{"IMAGE_UID": "1000"}, {"IMAGE_GID": "1000"}])
def test_deploy_script_refuses_when_the_image_user_does_not_own_the_data(tmp_path, extra):
    if os.getuid() == 1000 or os.getgid() == 1000:
        extra = {name: "1500" for name in extra}
    done = _deploy(tmp_path, flat=True, **extra)
    assert done.returncode == 1 and "refused: data-owner-mismatch" in done.stderr
    _nothing_changed(tmp_path)


def test_deploy_script_refuses_when_the_service_user_is_not_the_image_user(tmp_path):
    """Review of old repo #863: the data and the image agree, but the units run as another user,
    who could not take a restart request from the image user's control folder."""
    other = "1500" if os.getuid() != 1500 else "1600"
    # The data folder reads as the image user's (a stat in front of the real one, for that path
    # only); the image runs as `other`; the service user stays the test's own.
    fake = tmp_path / "fakebin"
    fake.mkdir()
    shim = fake / "stat"
    shim.write_text(
        '#!/bin/sh\nfor last; do :; done\n'
        f'if [ "$last" = "{tmp_path}/data" ] && [ "$2" = "%u:%g" ]; then\n'
        f'  echo "{other}:{other}"; exit 0\nfi\nexec /usr/bin/stat "$@"\n', "utf-8")
    shim.chmod(0o755)
    docker, systemctl, units, etc = _fake_server(tmp_path, True)
    (tmp_path / "data").mkdir()
    env = _script_env(units, systemctl, docker, IMAGE_UID=other, IMAGE_GID=other)
    env["PATH"] = f"{fake}:{env['PATH']}"
    done = subprocess.run([str(SCRIPT), COMMIT, str(etc), str(tmp_path / "data")],
                          capture_output=True, text=True, env=env, check=False)
    assert done.returncode == 1 and "refused: service-user-mismatch" in done.stderr, done.stderr
    _nothing_changed(tmp_path)


def test_every_unit_that_uses_the_data_folder_requires_its_mount(config_path, repo, tmp_path):
    out = tmp_path / "out"
    _render(config_path, out)
    for unit in [*out.glob("*.service"), *out.glob("*.path")]:
        assert "RequiresMountsFor=/srv/tickr/data\n" in unit.read_text("utf-8"), unit.name


def test_deploy_script_refuses_when_not_flat(tmp_path):
    done = _deploy(tmp_path, flat=False)
    assert done.returncode == 1 and "not proven flat" in done.stderr
    _nothing_changed(tmp_path)


def test_deploy_script_installs_the_units_when_flat(tmp_path):
    done = _deploy(tmp_path, flat=True)
    assert done.returncode == 0, done.stderr
    assert sorted(p.name for p in (tmp_path / "units").iterdir()) == [
        "tickr-bot-restart.path", "tickr-bot-start.path", "tickr-bot.service",
        "tickr-bot.timer"]
    assert (tmp_path / "etc" / "ports.env").exists() and (tmp_path / "etc" / "limits.env").exists()
    log = (tmp_path / "systemctl.log").read_text("utf-8")
    assert "daemon-reload" in log and "tickr-bot.timer" in log
    assert re.search(r"(?m)^enable .*tickr-bot-restart\.path", log)
    assert re.search(r"(?m)^start .*tickr-bot-restart\.path", log)
    assert re.search(r"(?m)^enable .*tickr-bot-start\.path", log)
    assert re.search(r"(?m)^start .*tickr-bot-start\.path", log)
    # The control folder: created by the deploy, the service account's only.
    control = tmp_path / "data" / "control"
    assert control.is_dir() and stat.S_IMODE(control.stat().st_mode) == 0o700
    assert control.stat().st_uid == os.getuid()
    # The backtest's AI comes back after a reboot and runs the new release.
    assert re.search(r"(?m)^enable .*tickr-backtest-ai\.service", log)
    assert re.search(r"(?m)^restart .*tickr-backtest-ai\.service", log)
    # The bot unit is never started or restarted by a deploy.
    assert not re.search(r"(start|restart) .*tickr-bot\.service", log)
    # Both token folders exist before the API's tmpfs masks them (Docker would make them root's),
    # and so does the backtest's folder before its AI mounts it.
    for name in ("token-a", "token-b", "past"):
        folder = tmp_path / "data" / name
        assert folder.is_dir() and stat.S_IMODE(folder.stat().st_mode) == 0o700
        assert folder.stat().st_uid == os.getuid()


def test_a_deploy_holds_the_timed_jobs_only_while_it_reloads_the_timers(tmp_path):
    """A moved start time makes systemd run an overdue timer at the reload: the timed units skip
    a start while the hold file is there, and it is gone before the API restarts."""
    done = _deploy(tmp_path, flat=True)
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "held.log").read_text("utf-8").split() == [
        "daemon-reload", "enable", "start"]
    assert not (tmp_path / "deploying").exists()


@pytest.mark.parametrize("step", ["daemon-reload", "enable", "start"])
def test_a_deploy_that_fails_while_reloading_leaves_no_hold(tmp_path, step):
    done = _deploy(tmp_path, flat=True, SYSTEMCTL_FAILS=step)
    assert done.returncode != 0
    assert step in (tmp_path / "held.log").read_text("utf-8").split()
    assert not (tmp_path / "deploying").exists()


@pytest.mark.parametrize("signal", ["HUP", "INT", "TERM"])
@pytest.mark.parametrize("step", ["daemon-reload", "start"])
def test_an_interrupted_deploy_leaves_no_hold(tmp_path, step, signal):
    done = _deploy(tmp_path, flat=True, SIGNALLED_AT=step, SIGNAL=signal)
    assert done.returncode == 1, done.stderr
    held = (tmp_path / "held.log").read_text("utf-8").split()
    assert held[-1] == step  # it ended there
    assert not (tmp_path / "deploying").exists()


def test_a_deploy_names_the_timed_units_whose_start_it_skipped(tmp_path):
    """Only a unit whose start came during the hold and was skipped: not one started normally
    meanwhile, nor one skipped at some earlier time."""
    bot, nightly, preflight = ("tickr-bot.service", "tickr-nightly-fetch.service",
                               "tickr-preflight.service")
    done = _deploy(tmp_path, flat=True, CHECKED=f"{bot} {preflight}",
                   SKIPPED=f"{bot} {nightly}")
    assert done.returncode == 0, done.stderr
    named = re.findall(r"warning: start-skipped: the timer of (\S+) ", done.stderr)
    assert named == [bot]


@pytest.mark.parametrize("fails", ["before", "after", "ConditionResult"])
def test_a_deploy_says_when_systemd_does_not_tell_whether_a_start_was_skipped(tmp_path, fails):
    done = _deploy(tmp_path, flat=True, SHOW_FAILS=fails)
    assert done.returncode == 0, done.stderr
    named = re.findall(r"warning: start-skip-unknown: .* start of (\S+) was", done.stderr)
    assert sorted(named) == ["tickr-bot.service", "tickr-nightly-fetch.service",
                             "tickr-preflight.service", "tickr-watchdog.service"]
    assert "start-skipped" not in done.stderr and "deployed:" in done.stdout


def test_a_deploy_without_a_skipped_start_warns_of_nothing(tmp_path):
    assert "warning: start-skip" not in _deploy(tmp_path, flat=True).stderr


def test_every_unit_a_timer_starts_is_held_during_a_deploy(config_path, repo, tmp_path):
    out = tmp_path / "out"
    _render(config_path, out)
    timers = sorted(out.glob("*.timer"))
    assert timers
    for timer in timers:
        unit = timer.with_suffix(".service")
        assert "ConditionPathExists=!/run/tickr-deploying\n" in unit.read_text("utf-8"), unit
    script = SCRIPT.read_text("utf-8")
    (timed,) = re.findall(r'(?m)^timed="(.*)"$', script)
    assert sorted(timed.split()) == [t.with_suffix(".service").name for t in timers]
    assert "hold=${TICKR_DEPLOY_HOLD:-/run/tickr-deploying}" in script


def test_deploy_script_keeps_an_existing_token_folder_as_it_is(tmp_path):
    (tmp_path / "data").mkdir()
    token = tmp_path / "data" / "token-a"
    token.mkdir(mode=0o700)
    (token / "kept").write_text("x", "utf-8")
    done = _deploy(tmp_path, flat=True)
    assert done.returncode == 0, done.stderr
    assert (token / "kept").read_text("utf-8") == "x"


@pytest.mark.parametrize("extra, make", [
    ({"OTHER_TOKEN_DIR": ""}, None),
    ({"OTHER_TOKEN_DIR": "../x"}, None),
    ({}, "link"),
    ({}, "file"),
])
def test_deploy_script_refuses_a_token_folder_it_cannot_hide(tmp_path, extra, make):
    (tmp_path / "data").mkdir()
    target = tmp_path / "data" / "token-b"
    if make == "link":
        (tmp_path / "elsewhere").mkdir()
        target.symlink_to(tmp_path / "elsewhere")
    elif make == "file":
        target.write_text("", "utf-8")
    done = _deploy(tmp_path, flat=True, **extra)
    assert done.returncode == 1 and "refused: token-dir-unsafe" in done.stderr
    assert list((tmp_path / "units").iterdir()) == []
    assert not (tmp_path / "systemctl.log").exists()


def test_deploy_script_keeps_an_existing_backtest_folder_as_it_is(tmp_path):
    past = tmp_path / "data" / "past"
    past.mkdir(parents=True, mode=0o700)
    (past / "kept").write_text("x", "utf-8")
    done = _deploy(tmp_path, flat=True)
    assert done.returncode == 0, done.stderr
    assert (past / "kept").read_text("utf-8") == "x"


@pytest.mark.parametrize("extra, make", [
    ({"BACKTEST_DIR": ""}, None),
    ({"BACKTEST_DIR": "../x"}, None),
    ({}, "link"),
    ({}, "file"),
])
def test_deploy_script_refuses_a_backtest_folder_it_cannot_mount(tmp_path, extra, make):
    (tmp_path / "data").mkdir()
    target = tmp_path / "data" / "past"
    if make == "link":
        (tmp_path / "elsewhere").mkdir()
        target.symlink_to(tmp_path / "elsewhere")
    elif make == "file":
        target.write_text("", "utf-8")
    done = _deploy(tmp_path, flat=True, **extra)
    assert done.returncode == 1 and "refused: backtest-dir-unsafe" in done.stderr
    assert list((tmp_path / "units").iterdir()) == []
    assert not (tmp_path / "systemctl.log").exists()


def _deploy_with_bot(tmp_path: Path, state: str, **extra: str) -> subprocess.CompletedProcess:
    """A deploy of COMMIT while the bot container of an older release is in `state`."""
    (tmp_path / "bot-container").write_text(f"{state} {REGISTRY}:{'f' * 40}\n", "utf-8")
    return _deploy(tmp_path, flat=True, **extra)


def test_deploy_script_removes_a_stopped_bot_container_of_the_old_release(tmp_path):
    done = _deploy_with_bot(tmp_path, "exited")
    assert done.returncode == 0, done.stderr
    # Removed: the next Start or scheduled start creates the bot from the new release.
    assert not (tmp_path / "bot-container").exists()
    etc, data = tmp_path / "etc", tmp_path / "data"
    [rm] = [c for c in _calls(tmp_path) if c.startswith("compose ") and " rm " in c]
    assert rm == (f"compose --env-file {etc}/limits.env -f {etc}/compose.yaml -p tickr "
                  "--profile jobs rm -f bot")
    assert " -s" not in rm and "--stop" not in rm  # never stops a running container
    lock = data / "control" / systemd.COMPOSE_LOCK
    assert lock.is_file() and stat.S_IMODE(lock.stat().st_mode) == 0o600
    assert '"$control/' + systemd.COMPOSE_LOCK + '"' in SCRIPT.read_text("utf-8")


def test_deploy_script_refuses_while_the_bot_container_runs_and_never_touches_it(tmp_path):
    # Flat is not enough: a running bot keeps the previous release's image, and Start would
    # start its stopped container as it is after it ends.
    done = _deploy_with_bot(tmp_path, "running")
    assert done.returncode == 1 and "refused: bot-running:" in done.stderr
    assert (tmp_path / "bot-container").read_text("utf-8") == f"running {REGISTRY}:{'f' * 40}\n"
    composes = [c for c in _calls(tmp_path) if c.startswith("compose ")]
    assert len(composes) == 1 and composes[0].endswith(" ps --status running -q bot")
    assert f" -f {tmp_path}/etc/compose.yaml -p tickr " in composes[0]
    # Nothing installed: no unit, no limits.env, no systemctl call.
    assert list((tmp_path / "units").iterdir()) == []
    assert sorted(p.name for p in (tmp_path / "etc").iterdir()) == COPIED
    assert not (tmp_path / "systemctl.log").exists()


def test_deploy_script_refuses_when_it_cannot_read_whether_the_bot_runs(tmp_path):
    done = _deploy_with_bot(tmp_path, "exited", PS_FAILS="1")
    assert done.returncode == 1 and "refused: bot-state-unknown:" in done.stderr
    assert (tmp_path / "bot-container").exists()
    assert list((tmp_path / "units").iterdir()) == []
    assert not (tmp_path / "systemctl.log").exists()


def test_deploy_script_refuses_when_the_stopped_bot_container_cannot_be_removed(tmp_path):
    done = _deploy_with_bot(tmp_path, "exited", RM_FAILS="1")
    assert done.returncode == 1 and "refused: bot-container-not-removed:" in done.stderr
    assert (tmp_path / "bot-container").exists()
    # The files were installed before it, but systemd was not reloaded and nothing enabled.
    assert not (tmp_path / "systemctl.log").exists()


def _deploy_with_watchdog(tmp_path: Path, running: bool, **extra: str):
    """A deploy of COMMIT while the watchdog container of an older release runs or not."""
    (tmp_path / "watchdog-container").write_text("running\n" if running else "exited\n", "utf-8")
    return _deploy(tmp_path, flat=True, **extra)


def test_deploy_script_recreates_a_running_watchdog_from_the_new_release(tmp_path):
    # A running watchdog would keep the previous release (its alerts and the Live Activity
    # publisher) until its next timer run.
    done = _deploy_with_watchdog(tmp_path, running=True)
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "watchdog-image").read_text("utf-8") == f"TICKR_IMAGE={IMAGE}\n"
    etc = tmp_path / "etc"
    [up] = [c for c in _calls(tmp_path) if c.startswith("compose ") and " up " in c]
    assert up == (f"compose --env-file {etc}/limits.env -f {etc}/compose.yaml -p tickr "
                  "--profile jobs up -d watchdog")
    # Under the compose lock (the fake docker refuses compose without it), before systemd.
    calls = _calls(tmp_path)
    assert calls.index(next(c for c in calls if "migrate-database" in c)) < calls.index(up)


def test_deploy_script_leaves_a_stopped_watchdog_to_its_timer(tmp_path):
    done = _deploy_with_watchdog(tmp_path, running=False)
    assert done.returncode == 0, done.stderr
    assert not any(" up " in c for c in _calls(tmp_path) if c.startswith("compose "))


@pytest.mark.parametrize(("extra", "cause"), [
    ({"WATCHDOG_PS_FAILS": "1"}, "watchdog-state-unknown"),
    ({"WATCHDOG_UP_FAILS": "1"}, "watchdog-not-recreated"),
    ({"WATCHDOG_PS2_FAILS": "1"}, "watchdog-state-unknown"),
    ({"WATCHDOG_INSPECT_FAILS": "1"}, "watchdog-state-unknown"),
    ({"WATCHDOG_GONE_AFTER_UP": "1"}, "watchdog-not-running"),
    ({"WATCHDOG_POLICY": "no"}, "watchdog-restart-policy"),
    ({"WATCHDOG_POLICY": ""}, "watchdog-restart-policy")])
def test_deploy_script_refuses_when_the_watchdog_cannot_be_read_or_recreated(tmp_path, extra,
                                                                            cause):
    done = _deploy_with_watchdog(tmp_path, running=True, **extra)
    assert done.returncode == 1 and f"refused: {cause}:" in done.stderr
    assert not (tmp_path / "systemctl.log").exists()  # systemd not reloaded, nothing restarted


def test_deploy_script_checks_the_watchdog_restart_policy_after_recreating_it(tmp_path):
    done = _deploy_with_watchdog(tmp_path, running=True)
    assert done.returncode == 0, done.stderr
    calls = _calls(tmp_path)
    up = next(c for c in calls if c.startswith("compose ") and " up " in c)
    inspect = "inspect -f {{.HostConfig.RestartPolicy.Name}} 4567cdef"
    assert inspect in calls and calls.index(up) < calls.index(inspect)


def test_deploy_script_refuses_when_the_watchdog_is_not_enabled_at_boot(tmp_path):
    # A reboot would then start no watchdog when Docker's own early start is refused.
    done = _deploy(tmp_path, flat=True, WATCHDOG_DISABLED="1")
    assert done.returncode == 1 and "refused: watchdog-not-enabled:" in done.stderr
    log = (tmp_path / "systemctl.log").read_text("utf-8")
    assert re.search(r"(?m)^enable .*tickr-watchdog\.service", log)
    assert log.rstrip().endswith("is-enabled tickr-watchdog.service")


def test_deploy_script_refuses_when_the_database_cannot_be_migrated(tmp_path):
    # The API of the new release reads only its own schema: a deploy that cannot migrate stops
    # before systemd is told about the new units, and says so.
    done = _deploy_with_bot(tmp_path, "exited", MIGRATE_FAILS="1")
    assert done.returncode == 1 and "refused: database-not-migrated:" in done.stderr
    assert not (tmp_path / "bot-container").exists()  # removed before the migration
    assert not (tmp_path / "systemctl.log").exists()


def test_the_bots_grace_period_is_the_exit_timeout_from_config_only(config_path, repo, tmp_path):
    cfg = _pinned(config_path)
    out = tmp_path / "out"
    systemd.render_all(cfg, repo / "ops" / "systemd", out, _values(cfg))
    rendered = (out / "limits.env").read_text("utf-8")
    assert rendered == (f"TICKR_BOT_EXIT_TIMEOUT={cfg.runtime.bot_exit_timeout_seconds}\n"
                        f"TICKR_API_MEMORY_LIMIT_MB={cfg.runtime.api_memory_limit_mb}\n"
                        f"TICKR_CHART_FEED_ENV_VARIABLES={cfg.massive.api_key_variable}\n"
                        f"TICKR_TOKEN_DIR={cfg.connection.token_dir}\n"
                        "TICKR_OTHER_TOKEN_DIR=webull-token-production\n"
                        f"TICKR_BACKTEST_DIR={cfg.api.backtest_dir}\n"
                        f"TICKR_NIGHTLY_OUT={cfg.runtime.nightly_fetch_out}\n"
                        f"TICKR_NIGHTLY_ENV_VARIABLES={cfg.massive.api_key_variable}\n"
                        "TICKR_DATA_HOST=/srv/tickr/data\n"
                        f"TICKR_AUTH_SYNC_HOST={cfg.api.auth_sync_host_dir}\n"
                        "TICKR_AUTH_SYNC_MOUNT=/run/tickr-auth-sync\n"
                        "TICKR_KEYS_STATE=/srv/tickr-keys/state\n"
                        "TICKR_KEYS_SOCKET=/run/tickr-keys/socket\n"
                        "TICKR_KEYS_HANDOVER=/run/tickr-keys/handover\n"
                        "TICKR_KEYS_REPORT=/run/tickr-keys/report\n"
                        "TICKR_KEYS_OFF=true\n"
                        "TICKR_KEY_FILES=\n"
                        "TICKR_KEY_NAMES=\n"
                        "TICKR_AUTHORIZATION_HOST=/srv/tickr/authorization\n"
                        f"TICKR_IMAGE={IMAGE}\n")
    compose = (ROOT / "ops" / "docker" / "compose.yaml").read_text("utf-8")
    # compose reads the rendered value and holds no number of its own.
    assert re.findall(r"(?m)^\s*stop_grace_period: (.*)$", compose) == [
        "${TICKR_BOT_EXIT_TIMEOUT:?run render-systemd and load its limits.env}s"]
    limit = "${TICKR_API_MEMORY_LIMIT_MB:?run render-systemd and load its limits.env}m"
    assert re.findall(r"(?m)^\s*mem(?:swap)?_limit: (.*)$", compose) == [limit, limit]
    for job in ("api", "preflight", "bot", "watchdog", "nightly-fetch"):
        assert "EnvironmentFile=/srv/tickr/etc/limits.env\n" in (
            out / f"tickr-{job}.service").read_text("utf-8")


def test_the_nightly_fetch_unit_runs_the_compose_service_at_the_configured_time(
        config_path, repo, tmp_path):
    cfg = _pinned(config_path)
    out = tmp_path / "out"
    systemd.render_all(cfg, repo / "ops" / "systemd", out, _values(cfg))
    assert "--profile jobs run --rm nightly-fetch\n" in (
        out / "tickr-nightly-fetch.service").read_text("utf-8")
    assert "OnCalendar=Mon,Tue,Wed,Thu,Fri *-*-* 19:00:00 America/New_York" in (
        out / "tickr-nightly-fetch.timer").read_text("utf-8")
    assert re.search(r"(?m)^  nightly-fetch:$", (ROOT / "ops/docker/compose.yaml").read_text())


def test_deploy_script_installs_nothing_when_a_copy_fails(tmp_path):
    docker, systemctl, units, etc = _fake_server(tmp_path, True)
    # The units stage fine, then the etc files cannot be copied (a cp that fails into etc).
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cp = bin_dir / "cp"
    cp.write_text(f'#!/bin/sh\ncase "$2" in {etc}/*) exit 1 ;; esac\nexec /bin/cp "$@"\n',
                  "utf-8")
    cp.chmod(0o755)
    (tmp_path / "data").mkdir()
    done = subprocess.run(
        [str(SCRIPT), COMMIT, str(etc), str(tmp_path / "data")],
        capture_output=True, text=True, check=False,
        env={**_script_env(units, systemctl, docker), "PATH": f"{bin_dir}:/usr/bin:/bin"})
    assert done.returncode == 1 and "nothing was installed" in done.stderr
    assert list(units.iterdir()) == []  # no unit, and no staged file left behind
    assert not (tmp_path / "systemctl.log").exists()  # no daemon-reload


@pytest.mark.parametrize(("name", "kind"), [("restart-request", "restart"),
                                             ("start-request", "start")])
def test_deploy_script_refuses_over_a_waiting_request(tmp_path, name, kind):
    docker, systemctl, units, etc = _fake_server(tmp_path, True)
    control = tmp_path / "data" / "control"
    control.mkdir(parents=True)
    (control / name).write_text("{}\n", "utf-8")
    done = subprocess.run(
        [str(SCRIPT), COMMIT, str(etc), str(tmp_path / "data")], capture_output=True,
        text=True, check=False, env=_script_env(units, systemctl, docker))
    assert done.returncode == 1 and f"bot {kind} request is waiting" in done.stderr
    assert list(units.iterdir()) == [] and not (tmp_path / "systemctl.log").exists()
    assert (control / name).exists()  # left for the owner to read


def test_deploy_script_refuses_a_start_request_outside_the_control_folder(tmp_path):
    docker, systemctl, units, etc = _fake_server(tmp_path, True)
    docker.write_text(docker.read_text("utf-8").replace("control/start-request",
                                                        "other/start-request"), "utf-8")
    (tmp_path / "data").mkdir()
    done = subprocess.run(
        [str(SCRIPT), COMMIT, str(etc), str(tmp_path / "data")], capture_output=True,
        text=True, check=False, env=_script_env(units, systemctl, docker))
    assert done.returncode == 1 and "is not in the request folder" in done.stderr
    assert list(units.iterdir()) == [] and not (tmp_path / "systemctl.log").exists()


def test_the_restart_unit_restarts_once_with_the_bots_grace_and_never_retries(
        config_path, repo, tmp_path):
    cfg = _pinned(config_path)
    out = tmp_path / "out"
    systemd.render_all(cfg, repo / "ops" / "systemd", out, _values(cfg))
    service = (out / "tickr-bot-restart.service").read_text("utf-8")
    steps = re.findall(r"(?m)^ExecStart=(.*)$", service)
    assert steps == [
        "/bin/mv -fT /srv/tickr/data/control/restart-request "
        "/srv/tickr/data/control/restart-request.taken",
        "/usr/bin/docker run --rm --pull never --cap-drop ALL "
        "--security-opt no-new-privileges --network none --mount "
        "type=bind,source=/srv/tickr/data/control,target=/control,readonly --entrypoint python "
        f"{_values(cfg)['IMAGE']} -m tickr.runtime.restartrequest check-today "
        "/control/restart-request.taken",
        "/usr/bin/flock /srv/tickr/data/control/compose.lock "
        "/usr/bin/docker compose -f /srv/tickr/etc/compose.yaml -p tickr "
        "--profile jobs up -d --force-recreate --no-deps --pull never --no-build "
        f"-t {cfg.runtime.bot_exit_timeout_seconds} bot",
        "/bin/cat /srv/tickr/data/control/restart-request.taken"]
    assert "Type=oneshot\n" in service
    assert not re.search(r"(?m)^(Restart|StartLimit|ExecStartPre|ExecStopPost)", service)
    path = (out / "tickr-bot-restart.path").read_text("utf-8")
    assert "PathExists=/srv/tickr/data/control/restart-request\n" in path
    assert "Unit=tickr-bot-restart.service\n" in path


def test_the_start_unit_never_recreates_a_running_bot_and_never_retries(
        config_path, repo, tmp_path):
    cfg = _pinned(config_path)
    out = tmp_path / "out"
    systemd.render_all(cfg, repo / "ops" / "systemd", out, _values(cfg))
    service = (out / "tickr-bot-start.service").read_text("utf-8")
    steps = re.findall(r"(?m)^ExecStart=(.*)$", service)
    assert steps == [
        "/bin/mv -fT /srv/tickr/data/control/start-request "
        "/srv/tickr/data/control/start-request.taken",
        "/usr/bin/flock /srv/tickr/data/control/compose.lock "
        "/usr/bin/docker compose -f /srv/tickr/etc/compose.yaml -p tickr "
        "--profile jobs up -d --no-recreate --no-deps --pull never --no-build bot",
        "/bin/cat /srv/tickr/data/control/start-request.taken"]
    assert "--force-recreate" not in service and " restart " not in steps[1]
    assert "Type=oneshot\n" in service
    assert "After=tickr-bot-restart.service\n" in service  # never beside a restart
    assert not re.search(r"(?m)^(Restart|StartLimit|ExecStartPre|ExecStopPost)", service)
    path = (out / "tickr-bot-start.path").read_text("utf-8")
    assert "PathExists=/srv/tickr/data/control/start-request\n" in path
    assert "Unit=tickr-bot-start.service\n" in path


@pytest.mark.parametrize("value", ["other/start-request", "control/restart-request",
                                   "start-request", "/abs/control/start-request",
                                   "control/../start-request"])
def test_a_start_request_outside_the_control_folder_is_refused(config_path, repo, value):
    text = config_path.read_text("utf-8")
    old = 'server_start_request_file = "control/start-request"'
    assert old in text
    config_path.write_text(text.replace(old, f"server_start_request_file = {value!r}".replace(
        "'", '"')), "utf-8")
    cfg = _pinned(config_path)
    with pytest.raises(config_module.ConfigError, match="server_start_request_file"):
        _values(cfg)


def test_the_compose_project_name_is_tickr_and_data_is_the_host_folder():
    compose = (ROOT / "ops" / "docker" / "compose.yaml").read_text("utf-8")
    assert re.findall(r"(?m)^name: (.*)$", compose) == ["tickr"]
    # No Docker named volume: the host units see the containers' data folder.
    assert not re.search(r"(?m)^volumes:", compose)
    # Five volume lists hold it (x-tickr, x-with-env, x-with-key, api, chart-feed): a merged list is
    # replaced, never extended. backtest-ai mounts one folder of it.
    assert len(re.findall(r"source: \$\{TICKR_DATA_HOST:\?[^}]*\}\n", compose)) == 5
    assert compose.count("target: /app/data\n") == 5


COMPOSE_BOT = """name: tickr
services:
  api:
    stop_grace_period: 5s
  bot:
    image: tickr:local
    # a comment
{grace}    pid: host

  watchdog:
    stop_grace_period: 7s
"""


@pytest.mark.parametrize("grace,values,seconds", [
    ("    stop_grace_period: ${TICKR_BOT_EXIT_TIMEOUT:?load limits.env}s\n",
     {"TICKR_BOT_EXIT_TIMEOUT": "120"}, 120),
    ("    stop_grace_period: 45s\n", {}, 45),
    ('    stop_grace_period: "30"\n', {}, 30),
])
def test_the_bots_stop_grace_is_read_from_compose(grace, values, seconds):
    assert systemd.bot_stop_grace(COMPOSE_BOT.format(grace=grace), values) == seconds


@pytest.mark.parametrize("text,values", [
    (COMPOSE_BOT.format(grace=""), {}),  # none on the bot (api and watchdog's do not count)
    (COMPOSE_BOT.format(grace="    stop_grace_period: ${OTHER}s\n"), {}),  # not rendered
    (COMPOSE_BOT.format(grace="    stop_grace_period: 1m30s\n"), {}),  # another form
    (COMPOSE_BOT.format(grace="    stop_grace_period: 0s\n"), {}),
    (COMPOSE_BOT.format(grace="    stop_grace_period: ${T}s\n"), {"T": "soon"}),
    ("name: tickr\nservices:\n  api:\n    image: x\n", {}),  # no bot service
    ("name: tickr\n", {}),
])
def test_a_missing_or_unreadable_stop_grace_is_refused(text, values):
    with pytest.raises(config_module.ConfigError):
        systemd.bot_stop_grace(text, values)


def test_render_refuses_when_compose_gives_the_bot_no_grace(config_path, repo, tmp_path):
    cfg = _pinned(config_path)
    compose = repo / "ops" / "docker" / "compose.yaml"
    text = compose.read_text("utf-8")
    compose.write_text(re.sub(r"(?m)^\s*stop_grace_period: .*\n", "", text), "utf-8")
    with pytest.raises(config_module.ConfigError, match="no stop_grace_period"):
        _values(cfg)


@pytest.mark.parametrize("commit", [
    "", "main", COMMIT[:12], COMMIT + "0", COMMIT.upper(), COMMIT[:-1] + "g",
    f"{COMMIT[:20]} {COMMIT[21:]}"])
def test_deploy_script_refuses_a_bad_commit(tmp_path, commit):
    done = _deploy(tmp_path, flat=True, commit=commit)
    assert done.returncode == 1 and "refused: bad-commit" in done.stderr
    _nothing_changed(tmp_path)
    assert not (tmp_path / "docker.log").exists()


def test_deploy_script_needs_the_commit(tmp_path):
    docker, systemctl, units, etc = _fake_server(tmp_path, True)
    done = subprocess.run([str(SCRIPT)], capture_output=True, text=True, check=False,
                          env=_script_env(units, systemctl, docker))
    assert done.returncode == 2 and "usage:" in done.stderr and "COMMIT" in done.stderr


@pytest.mark.parametrize("registry", [
    None,  # no file
    "",  # empty file
    "AWS_DEFAULT_REGION=us-east-1\n",  # another variable only
    "TICKR_IMAGE_REPOSITORY=\n",
    f'TICKR_IMAGE_REPOSITORY="{REGISTRY}"\n',
    f"TICKR_IMAGE_REPOSITORY={REGISTRY}\nTICKR_IMAGE_REPOSITORY={REGISTRY}\n",
    f"TICKR_IMAGE_REPOSITORY={REGISTRY} extra\n",
    "TICKR_IMAGE_REPOSITORY=tickr-bot\n",  # no registry host
])
def test_deploy_script_refuses_an_unknown_registry(tmp_path, registry):
    done = _deploy(tmp_path, flat=True, registry=registry, no_registry=registry is None)
    assert done.returncode == 1 and "refused: registry-unknown" in done.stderr
    _nothing_changed(tmp_path)
    assert not (tmp_path / "docker.log").exists()


def test_deploy_script_reads_only_the_repository_from_the_registry_file(tmp_path):
    other = "TICKR_SOMETHING_ELSE=do-not-print-0451\n"
    done = _deploy(tmp_path, flat=True,
                   registry=f"# from user-data\n{other}TICKR_IMAGE_REPOSITORY={REGISTRY}\n")
    assert done.returncode == 0, done.stderr
    assert "do-not-print-0451" not in done.stdout + done.stderr
    # The registry address (an AWS account id on the server) is never printed either.
    assert REGISTRY not in done.stdout + done.stderr
    assert (tmp_path / "etc" / "limits.env").read_text("utf-8").endswith(f"TICKR_IMAGE={IMAGE}\n")


@pytest.mark.parametrize("present", ["", f"{REGISTRY}:{'f' * 40}", f"tickr:local {REGISTRY}"])
def test_deploy_script_refuses_when_the_release_image_is_not_on_the_host(tmp_path, present):
    done = _deploy(tmp_path, flat=True, PRESENT=present)
    assert done.returncode == 1 and "refused: image-missing" in done.stderr
    assert f"tickr-image-pull {COMMIT}" in done.stderr and REGISTRY not in done.stderr
    _nothing_changed(tmp_path)
    # Only the inspect ran: no pull, no container.
    assert (tmp_path / "docker.log").read_text("utf-8") == f"image inspect {IMAGE}\n"


def _calls(tmp_path: Path) -> list[str]:
    return (tmp_path / "docker.log").read_text("utf-8").splitlines()


def test_deploy_script_runs_every_python_step_in_the_release_image_and_never_pulls(tmp_path):
    done = _deploy(tmp_path, flat=True)
    assert done.returncode == 0, done.stderr
    calls = _calls(tmp_path)
    assert calls[0] == f"image inspect {IMAGE}"
    # The fake docker fails every command that is not `run --pull never` of the release image:
    # the uid check, render-systemd and require-flat all ran in it; none may pull.
    runs = calls[1:-4] + calls[-2:-1]
    rights = "--cap-drop ALL --security-opt no-new-privileges"
    assert len(runs) == 6 and all(c.startswith(f"run --rm --pull never {rights} ") for c in runs)
    # Last: the running-bot check, then (after the install) the removal of a stopped bot
    # container, the database migration, and the running-watchdog check; compose never pulls.
    assert calls[-4].startswith("compose ") and calls[-4].endswith(" ps --status running -q bot")
    assert calls[-3].startswith("compose ") and calls[-3].endswith(" rm -f bot")
    assert calls[-1].startswith("compose ") and calls[-1].endswith(
        " ps --status running -q watchdog")
    assert sum(f"--entrypoint id {IMAGE} -" in c for c in runs) == 2
    etc, data = tmp_path / "etc", tmp_path / "data"
    [render] = [c for c in runs if " render-systemd " in c]
    assert "--network none --entrypoint python " in render
    assert f"type=bind,source={etc}/bot.toml,target=/app/config/bot.toml,readonly" in render
    assert f"type=bind,source={etc}/compose.yaml,target={etc}/compose.yaml,readonly" in render
    assert f" {IMAGE} -m tickr.runtime --config /app/config/bot.toml render-systemd " in render
    assert f"--compose {etc}/compose.yaml --etc {etc} " in render
    assert f"--data {data} " in render and f"--image {IMAGE} --out /out" in render
    [flat] = [c for c in runs if c.endswith(" require-flat")]
    assert "--network host -e TICKR_ENV_FILE=/run/tickr/env " in flat
    assert f"type=bind,source={etc}/bot.toml,target=/app/config/bot.toml,readonly" in flat
    assert "type=bind,source=/run/tickr/env,target=/run/tickr/env,readonly" in flat
    assert f"type=bind,source={data},target=/app/data " in flat
    assert "--entrypoint" not in flat  # the image's entrypoint sources the env file
    assert flat.endswith(f" {IMAGE} python -m tickr.runtime --config /app/config/bot.toml "
                         "require-flat")
    migrate = calls[-2]
    assert "--network none --entrypoint python " in migrate
    assert f"type=bind,source={etc}/bot.toml,target=/app/config/bot.toml,readonly" in migrate
    assert f"type=bind,source={data},target=/app/data " in migrate
    assert "/run/tickr/env" not in migrate  # no credential is needed to migrate
    assert migrate.endswith(f" {IMAGE} -m tickr.runtime --config /app/config/bot.toml "
                            "migrate-database")


def _on_server(tmp_path: Path, suffix: str) -> None:
    (tmp_path / "aws.env").write_text(
        f"AWS_DEFAULT_REGION=us-east-1\nTICKR_SERVER_SUFFIX={suffix}\n", "utf-8")


@pytest.mark.parametrize("suffix,asked", [("", []), ("-second", ["second"])])
def test_deploy_script_checks_the_config_of_a_further_server_only(tmp_path, suffix, asked):
    _on_server(tmp_path, suffix)
    done = _deploy(tmp_path, flat=True)
    assert done.returncode == 0, done.stderr
    assert [c.rpartition(" ")[2] for c in _calls(tmp_path)
            if " tickr.serverconfig " in c] == asked


def test_deploy_script_refuses_the_first_servers_config_on_a_further_server(tmp_path):
    docker, systemctl, units, etc = _fake_server(tmp_path, True)
    _on_server(tmp_path, "-second")
    (etc / "bot.toml").write_text("# another server's\n", "utf-8")
    (tmp_path / "data").mkdir()
    done = subprocess.run(
        [str(SCRIPT), COMMIT, str(etc), str(tmp_path / "data")], capture_output=True,
        text=True, check=False, env=_script_env(units, systemctl, docker))
    assert done.returncode == 1 and "refused: config-mismatch" in done.stderr
    _nothing_changed(tmp_path)


@pytest.mark.parametrize("suffix,extra,cause", [
    ("-second", {"OWN_FAILS": "1"}, "config-mismatch"),
    ("second", {}, "server-unknown"), ("-Second", {}, "server-unknown"),
    ("-a b", {}, "server-unknown"), ("-a\nTICKR_SERVER_SUFFIX=-b", {}, "server-unknown")])
def test_deploy_script_refuses_a_server_it_cannot_name(tmp_path, suffix, extra, cause):
    _on_server(tmp_path, suffix)
    done = _deploy(tmp_path, flat=True, **extra)
    assert done.returncode == 1 and f"refused: {cause}" in done.stderr
    _nothing_changed(tmp_path)


def test_deploy_script_refuses_a_server_without_its_aws_file(tmp_path):
    done = _deploy(tmp_path, flat=True, TICKR_AWS_FILE=str(tmp_path / "lost.env"))
    assert done.returncode == 1 and "refused: server-unknown" in done.stderr
    _nothing_changed(tmp_path)


def test_deploy_script_needs_no_clone(tmp_path):
    # The server has no clone and no virtualenv: the deploy runs from an empty folder with only
    # ETC_DIR (bot.toml, compose.yaml) and DATA_DIR.
    work = tmp_path / "empty"
    work.mkdir()
    docker, systemctl, units, etc = _fake_server(tmp_path, True)
    (tmp_path / "data").mkdir()
    done = subprocess.run(
        [str(SCRIPT), COMMIT, str(etc), str(tmp_path / "data")], capture_output=True,
        text=True, check=False, cwd=work, env=_script_env(units, systemctl, docker))
    assert done.returncode == 0, done.stderr
    assert list(work.iterdir()) == []
    assert not any(p.name in ("repo", ".venv") for p in tmp_path.rglob("*"))
    script = SCRIPT.read_text("utf-8")
    assert ".venv" not in script and "/srv/tickr/repo" not in script
    assert "ops/docker/compose.yaml\"" not in script


@pytest.mark.parametrize("missing,cause", [("bot.toml", "config-missing"),
                                           ("compose.yaml", "compose-missing")])
def test_deploy_script_refuses_without_the_copied_host_files(tmp_path, missing, cause):
    docker, systemctl, units, etc = _fake_server(tmp_path, True)
    (etc / missing).unlink()
    (tmp_path / "data").mkdir()
    done = subprocess.run(
        [str(SCRIPT), COMMIT, str(etc), str(tmp_path / "data")], capture_output=True,
        text=True, check=False, env=_script_env(units, systemctl, docker))
    assert done.returncode == 1 and f"refused: {cause}" in done.stderr
    assert list(units.iterdir()) == [] and not (tmp_path / "systemctl.log").exists()
    assert _calls(tmp_path) == [f"image inspect {IMAGE}"]


@pytest.mark.parametrize("which", ["etc", "data"])
def test_deploy_script_refuses_a_relative_folder(tmp_path, which):
    docker, systemctl, units, etc = _fake_server(tmp_path, True)
    (tmp_path / "data").mkdir()
    args = ["etc", str(tmp_path / "data")] if which == "etc" else [str(etc), "data"]
    done = subprocess.run([str(SCRIPT), COMMIT, *args], capture_output=True, text=True,
                          check=False, cwd=tmp_path, env=_script_env(units, systemctl, docker))
    assert done.returncode == 1 and "refused: path-not-absolute" in done.stderr
    _nothing_changed(tmp_path)


def test_deploy_script_refuses_a_compose_file_that_is_not_the_images(tmp_path):
    other = tmp_path / "image-compose.yaml"
    other.write_text("name: tickr\n# another commit\n", "utf-8")
    done = _deploy(tmp_path, flat=True, IMAGE_COMPOSE=str(other))
    assert done.returncode == 1 and "refused: compose-mismatch" in done.stderr
    _nothing_changed(tmp_path)
    assert not any(" render-systemd " in c for c in _calls(tmp_path))
    (tmp_path / "b").mkdir()
    unreadable = _deploy(tmp_path / "b", flat=True, IMAGE_COMPOSE=str(tmp_path / "none"))
    assert unreadable.returncode == 1 and "refused: compose-mismatch" in unreadable.stderr


def test_deploy_script_refuses_when_the_uid_check_cannot_run_the_release_image(tmp_path):
    done = _deploy(tmp_path, flat=True, ID_FAILS="1")
    assert done.returncode == 1 and "refused: image-user-unknown" in done.stderr
    _nothing_changed(tmp_path)
    assert not any(" render-systemd " in c for c in _calls(tmp_path))


def test_deploy_script_refuses_units_rendered_for_another_image(tmp_path):
    done = _deploy(tmp_path, flat=True, RENDER_IMAGE="tickr:local")
    assert done.returncode == 1 and "does not name the release image" in done.stderr
    _nothing_changed(tmp_path)
    assert not any(c.endswith(" require-flat") for c in _calls(tmp_path))


def test_compose_runs_only_the_image_it_is_given():
    compose = (ROOT / "ops" / "docker" / "compose.yaml").read_text("utf-8")
    assert not re.search(r"(?m)^\s*build:", compose)
    assert re.findall(r"(?m)^\s*image: (.*)$", compose) == [
        "${TICKR_IMAGE:?image to run; on the server deploy-server.sh writes it into limits.env}"]
    assert re.findall(r"(?m)^\s*pull_policy: (.*)$", compose) == ["never"]


COMPOSE_VALUES = {"TICKR_CONFIG_HOST": "/srv/tickr/etc/bot.toml",
                  "TICKR_ENV_FILE_HOST": "/run/tickr/env", "TICKR_BOT_EXIT_TIMEOUT": "1",
                  "TICKR_API_MEMORY_LIMIT_MB": "1024", "TICKR_CHART_FEED_ENV_VARIABLES": "K,S",
                  "TICKR_TOKEN_DIR": "webull-token-sandbox",
                  "TICKR_OTHER_TOKEN_DIR": "webull-token-production",
                  "TICKR_BACKTEST_DIR": "backtest",
                  "TICKR_NIGHTLY_OUT": "data/backtest",
                  "TICKR_NIGHTLY_ENV_VARIABLES": "M",
                  "TICKR_DATA_HOST": "/srv/tickr/data",
                  "TICKR_AUTH_SYNC_HOST": "/srv/tickr/auth/sync",
                  "TICKR_AUTH_SYNC_MOUNT": "/run/tickr-auth-sync",
                  "TICKR_KEYS_STATE": "/srv/tickr-keys/state",
                  "TICKR_KEYS_SOCKET": "/run/tickr-keys/socket",
                  "TICKR_KEYS_HANDOVER": "/run/tickr-keys/handover",
                  "TICKR_KEYS_REPORT": "/run/tickr-keys/report",
                  "TICKR_KEYS_OFF": "false",
                  "TICKR_KEY_FILES": "", "TICKR_KEY_NAMES": "",
                  "TICKR_AUTHORIZATION_HOST": "/srv/tickr/authorization"}


def _compose_config(*args: str, **values: str) -> subprocess.CompletedProcess:
    # Only named variables reach compose (CLAUDE.md rule 10): never this process's environment.
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/nonexistent", **values}
    return subprocess.run(
        ["docker", "compose", "-f", str(ROOT / "ops" / "docker" / "compose.yaml"),
         "--profile", "jobs", "config", *args], capture_output=True, text=True, check=False,
        env=env)


def _has_compose() -> bool:
    try:
        return _compose_config("--help").returncode == 0
    except OSError:
        return False


@pytest.mark.skipif(not _has_compose(), reason="docker compose is not installed here "
                    "(ci.yml's docker-image job runs the same check)")
def test_compose_config_resolves_every_service_to_tickr_image():
    done = _compose_config("--images", **COMPOSE_VALUES, TICKR_IMAGE=IMAGE)
    assert done.returncode == 0, done.stderr
    assert set(done.stdout.split()) == {IMAGE}
    missing = _compose_config("-q", **COMPOSE_VALUES)
    assert missing.returncode != 0 and "TICKR_IMAGE" in missing.stderr


def test_the_api_mounts_tickr_auth_s_socket_folder_read_only_where_its_config_looks(config_path):
    cfg = _pinned(config_path)
    values = systemd.compose_values(cfg, "/srv/tickr/data", IMAGE)
    assert values["TICKR_AUTH_SYNC_HOST"] == cfg.api.auth_sync_host_dir
    assert values["TICKR_AUTH_SYNC_MOUNT"] == str(Path(cfg.api.auth_sync_socket).parent)
    compose = (ROOT / "ops" / "docker" / "compose.yaml").read_text("utf-8")
    api = compose.split("\n  api:\n", 1)[1].split("\n  chart-feed:\n", 1)[0]
    assert ("source: ${TICKR_AUTH_SYNC_HOST:?run render-systemd and load its limits.env}\n"
            "        target: ${TICKR_AUTH_SYNC_MOUNT:?run render-systemd and load its "
            "limits.env}\n        read_only: true\n        bind:\n"
            "          create_host_path: false") in api
    assert compose.count("TICKR_AUTH_SYNC_HOST") == 1  # the API only, never a job or the bot
    auth = tomllib.loads((ROOT / "config" / "auth.toml").read_text("utf-8"))["sync"]
    assert values["TICKR_AUTH_SYNC_MOUNT"] == auth["socket_dir"]
    auth_compose = (ROOT / "ops" / "auth" / "compose.yaml").read_text("utf-8")
    assert f"target: {auth['socket_dir']}\n" in auth_compose
    assert "target: /run/tickr-auth-sync\n        bind:\n          create_host_path: false" \
        in auth_compose


@pytest.mark.parametrize(("key", "value"), [
    ("auth_sync_host_dir", "auth/sync"), ("auth_sync_host_dir", "/"),
    ("auth_sync_host_dir", "/.."), ("auth_sync_host_dir", "/srv/tickr/auth/sync/../../.."),
    ("auth_sync_socket", "/snapshot.sock"), ("auth_sync_socket", "/run/../app/data/x.sock")])
def test_a_socket_folder_that_is_not_a_plain_absolute_path_below_root_is_refused(config_path, key,
                                                                                value):
    text = config_path.read_text("utf-8")
    old = {"auth_sync_host_dir": 'auth_sync_host_dir = "/srv/tickr/auth/sync"',
           "auth_sync_socket": 'auth_sync_socket = "/run/tickr-auth-sync/snapshot.sock"'}[key]
    assert old in text
    config_path.write_text(text.replace(old, f'{key} = "{value}"'), "utf-8")
    with pytest.raises(config_module.ConfigError, match=key):
        systemd.compose_values(config_module.load(config_path), "/srv/tickr/data", IMAGE)


@pytest.mark.skipif(not _has_compose(), reason="docker compose is not installed here "
                    "(ci.yml's docker-image job runs the same check)")
def test_every_single_file_bind_refuses_a_missing_source_instead_of_making_a_folder():
    # Docker restarts the unless-stopped services at boot, possibly before tickr-secrets.service
    # has written /run/tickr/env: a bind that may create its source would leave a root-owned
    # folder there, and tickr-secrets could never write the file again.
    done = _compose_config("--format", "json", **COMPOSE_VALUES, TICKR_IMAGE=IMAGE)
    assert done.returncode == 0, done.stderr
    files = {COMPOSE_VALUES["TICKR_CONFIG_HOST"], COMPOSE_VALUES["TICKR_ENV_FILE_HOST"]}
    assert _file_binds(json.loads(done.stdout), files) >= 8  # bot.toml everywhere, env in jobs
    auth_values = {"TICKR_AUTH_IMAGE": IMAGE, "TICKR_AUTH_UID": "1501",
                   "TICKR_AUTH_CONFIG_HOST": "/srv/tickr/auth/etc/auth.toml",
                   "TICKR_AUTH_ENV_HOST": "/run/tickr-auth/env",
                   "TICKR_AUTH_DATA_HOST": "/srv/tickr/auth/data",
                   "TICKR_AUTH_SYNC_HOST": "/srv/tickr/auth/sync"}
    auth = subprocess.run(
        ["docker", "compose", "-f", str(ROOT / "ops" / "auth" / "compose.yaml"), "config",
         "--format", "json"], capture_output=True, text=True, check=False,
        env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/nonexistent", **auth_values})
    assert auth.returncode == 0, auth.stderr
    assert _file_binds(json.loads(auth.stdout), {auth_values["TICKR_AUTH_CONFIG_HOST"],
                                                 auth_values["TICKR_AUTH_ENV_HOST"]}) == 2


def _file_binds(project: dict, files: set[str]) -> int:
    """How many binds of `files` the compose project has; each must refuse a missing source."""
    seen = 0
    for name, service in project["services"].items():
        for volume in service.get("volumes", []):
            if volume["type"] == "bind" and volume["source"] in files:
                seen += 1
                assert volume.get("bind", {}).get("create_host_path") is False, (name, volume)
    return seen
