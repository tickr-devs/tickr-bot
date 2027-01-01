"""`tickr demo`: fill a separate folder with a made-up trading day and serve it to the apps.

The real bot (`tickr run`, cli.main) runs on a simulated exchange (`tickr.demo.world`)
instead of Webull: the broker, the market data, the clock, `sleep` and the notifier are
replaced, everything else is the code the owner runs. So the database, the status and account files,
the capture and decision files are exactly what the bot writes on a real day.

Steps:
1. `<root_dir>` (default `demo/`) is rebuilt: a copy of config/ and strategies/ whose bot.toml
   runs as environment `[demo] environment`, with the demo's API port, strategy, observers and
   position slots. Its
   data_dir lands inside that folder, never in the real one.
2. Each past session runs from `bot_start` to `past_stop` on a fast clock.
3. The demo day (today if it is a full session, else the latest full session before it) runs
   fast up to `clock`, then in real time with the local API on bot.toml `[api] demo_port`, until
   `live_until` (then it exits 0) or Ctrl-C.
Steps 2 and 3 up to `clock` are replayed once per change of their inputs into the fixture
(`demo-fixture/`, `build_fixture`); a start copies it and serves within seconds.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Protocol

from tickr import cli
from tickr import config as config_module
from tickr.api import contract as api
from tickr.api.server import make_server, settings_from_config
from tickr.backtest.errors import BacktestError
from tickr.backtest.sessions import sessions_before
from tickr.calendar import CalendarRefused, SessionCalendar, ny_date_of
from tickr.demo.scenario import DemoCommand, Scenario, SymbolPlan, held
from tickr.demo.world import (
    World,
    cash_account,
    daily_history,
    day_bars,
    flat_bars,
    ny,
    session_minutes,
    textured,
    weekdays_before,
)
from tickr.runtime.massive_feed import IdleFeed
from tickr.store import MIGRATIONS, Store

MARKER = ".tickr-demo"  # marks a folder this command built and may delete
COPIED = ("config", "strategies")
COMMAND_SOURCE = "demo"
ONE_DAY = timedelta(days=1)
DEMO_DATA_DIR = "data"  # inside the demo folder, whatever the real bot.toml says
# Broker hosts and credential variable names in the demo copy point nowhere (RFC 2606 .invalid).
HOST_LINE = re.compile(r'^(\w+_host) = ".*"$', re.MULTILINE)
VARIABLE_LINE = re.compile(r'^(\w+_variable) = ".*"$', re.MULTILINE)
UNREACHABLE_HOST = "demo.invalid"
UNSET_VARIABLE_PREFIX = "TICKR_DEMO_NEVER_SET_"


class DemoRefused(Exception):
    """The demo cannot be built; the message is the single cause."""


class FixtureRefused(DemoRefused):
    """A fixture build of these inputs ran to its end and was refused (the day not flat, the
    bot failing, the archive refused by the start checks): building again gives the same, so it
    is recorded (`demo-fixture/<digest>.refused`) and not retried until the inputs change or an
    operator runs `tickr demo --build-fixture`."""


class Notifier:
    """Alerts of the demo bot go to the terminal, never to a real alert channel."""

    def notify(self, title: str, text: str) -> None:
        print(f"demo alert: {title}: {text}", file=sys.stderr, flush=True)


# --- the demo folder ---------------------------------------------------------------------------


def _set_line(text: str, key: str, value: str) -> str:
    pattern = re.compile(rf"^{re.escape(key)} = .*$", re.MULTILINE)
    if len(pattern.findall(text)) != 1:
        raise DemoRefused(f"bot.toml does not have exactly one `{key} =` line")
    return pattern.sub(lambda _: f"{key} = {value}", text)


def _table(text: str, header: str) -> str:
    """The body of `header`'s table in `text` (up to the next table), header line included."""
    start = text.find(header)
    if start < 0:
        raise DemoRefused(f"bot.toml has no {header}")
    following = re.search(r"^\[", text[start + len(header):], re.MULTILINE)
    end = len(text) if following is None else start + len(header) + following.start()
    return text[start:end].rstrip() + "\n"


def _open_environment(cfg: config_module.Config) -> str:
    """The first environment whose gate is open by configuration alone (no owner file)."""
    for name, env in cfg.environments.items():
        if env.trading_enabled and not env.requires_owner_authorization:
            return name
    raise DemoRefused("no environment trades without an owner authorization to copy")


def demo_root(repo: Path, scenario: Scenario) -> Path:
    return (repo / scenario.root_dir).resolve()


@contextlib.contextmanager
def running_lock(repo: Path, scenario: Scenario) -> Iterator[None]:
    """Held for the whole demo, taken before the folder is wiped: a second `tickr demo` on
    the same folder is refused while the first runs, and leaves its folder alone. The lock file
    sits beside the folder (the folder itself is deleted and rebuilt); the OS drops the lock
    when the process ends, however it ends."""
    root = demo_root(repo, scenario)
    path = root.with_name(root.name + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise DemoRefused(f"another `tickr demo` is running on {root}; "
                              "stop it first (its folder is left as it is)") from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def build_folder(repo: Path, scenario: Scenario) -> Path:
    """(Re)build the demo folder and return the path of its bot.toml."""
    base = config_module.load(repo / "config" / "bot.toml")
    root = demo_root(repo, scenario)
    if root == repo.resolve() or repo.resolve().is_relative_to(root):
        raise DemoRefused(f"[demo] root_dir {scenario.root_dir!r} would replace the repo")
    if base.api.demo_port == 0:
        raise DemoRefused("bot.toml [api] demo_port is 0: the demo has no port to serve on")
    if root == (base.root / base.run.data_dir).resolve():
        raise DemoRefused("[demo] root_dir is the real data_dir")
    if root.exists():
        if not (root / MARKER).is_file():
            raise DemoRefused(f"{root} exists and was not made by `tickr demo`; not touching it")
        shutil.rmtree(root)
    root.mkdir(parents=True)
    (root / MARKER).write_text("built by `tickr demo`; deleted and rebuilt by it\n", "utf-8")
    for part in COPIED:
        shutil.copytree(repo / part, root / part)
    path = root / "config" / "bot.toml"
    text = path.read_text("utf-8")
    # No credentials worker and no key: the copied environment would stay closed on a key entered on
    # the site, and the demo's API would read the real key's state of the others.
    text = _set_line(text, "web_broker_keys_enabled", "false")
    text = re.sub(r'^credential_state_file = "[^"]*"', 'credential_state_file = ""', text,
                  flags=re.MULTILINE)
    source = _open_environment(base)
    broker = base.environments[source].broker
    table = _table(text, f"[environments.{source}]")
    connection = _table(text, f"[brokers.{broker}.{source}]")
    text = _set_line(text, "environment", f'"{scenario.environment}"')
    text = _set_line(text, "port", str(base.api.demo_port))
    text = _set_line(text, "demo_port", "0")  # the demo's own API forwards nowhere
    text = _set_line(text, "active", f'"{scenario.strategy}"')
    text = _set_line(text, "observers", "[" + ", ".join(f'"{o}"' for o in scenario.observers)
                     + "]")
    text = _set_line(text, "max_open_positions", str(scenario.max_open_positions))
    text = _set_line(text, "data_dir", f'"{DEMO_DATA_DIR}"')
    text = _set_line(text, "start_bot_command", "[]")  # never the real bot's job
    # No trade events from the simulated exchange; asking for them loads the real broker's adapter.
    text = _set_line(text, "trade_event_wakes", "false")
    # The simulated world has only the regular session: no quotes on the Massive stream (the
    # replay runs `IdleFeed`) and no fills outside 09:30-16:00. A trade carried into the
    # post-market would go blind there and the bot would stop with it unsold, so the demo trades
    # the regular session alone and flattens it before 16:00.
    text = _set_line(text, "premarket_enabled", "false")
    text = _set_line(text, "postmarket_enabled", "false")
    # The copied environment keeps a choice file, handle key and database of its own: the config
    # refuses two environments sharing one.
    table = re.sub(r'^(account_choice_file|account_handle_key_file|runs_database_file) = "[^"]*"',
                   lambda m: f'{m[1]} = "{scenario.environment}-{DEMO_OWN_FILES[m[1]]}"',
                   table, flags=re.MULTILINE)
    text += (f"\n# Copy for `tickr demo`.\n[environments.{scenario.environment}]\n"
             f"{table.split(chr(10), 1)[1]}"
             f"\n# Copy for `tickr demo`.\n[brokers.{broker}.{scenario.environment}]\n"
             f"{connection.split(chr(10), 1)[1]}")
    path.write_text(_unreachable(text), "utf-8")
    cfg = config_module.load(path)  # refuse here, not half way through a day
    if not (cfg.root / cfg.run.data_dir).resolve().is_relative_to(root):
        raise DemoRefused("the demo data_dir is outside the demo folder")
    return path


# The demo environment's own files, named after it like the real ones in bot.toml.
DEMO_OWN_FILES = {"account_choice_file": "account-choice.json",
                  "account_handle_key_file": "account-handle.key",
                  "runs_database_file": "tickr.sqlite3"}


def _unreachable(text: str) -> str:
    """Every broker host and credential variable name in the copy points nowhere, so even
    `tickr --config demo/config/bot.toml run` outside the demo can never reach an account."""
    text = HOST_LINE.sub(lambda m: f'{m.group(1)} = "{UNREACHABLE_HOST}"', text)
    return VARIABLE_LINE.sub(
        lambda m: f'{m.group(1)} = "{UNSET_VARIABLE_PREFIX}{m.group(1).upper()}"', text)


# --- running sessions --------------------------------------------------------------------------


def sessions(calendar: SessionCalendar, today: date, count: int) -> list[date]:
    """The `count` latest full trading sessions on or before `today`, oldest first. Half days
    (13:00 close) are skipped: the scenario's legs, `clock` and `live_until` are written for a
    full session and would leave a short one. Not for a session's bar history (`history_days`)."""
    found: list[date] = []
    day = today
    while len(found) < count:
        try:
            if not calendar.day(day).half_day:
                found.append(day)
        except CalendarRefused as exc:
            if exc.cause not in (exc.cause.WEEKEND, exc.cause.HOLIDAY):
                raise DemoRefused(f"calendar: {exc}") from exc
        day -= ONE_DAY
    return list(reversed(found))


def history_days(calendar: SessionCalendar, day: date, cfg: config_module.Config) -> list[date]:
    """The sessions before `day` whose bars the bot asks for, oldest first: the ones
    `data.history` reads, half days included. A day left out here has no bars in the simulated
    exchange, and the bot then refuses every symbol's history (EMPTY_SESSION) and buys nothing."""
    try:
        before = sessions_before(calendar, day, cfg.market_data.history_sessions,
                                 cfg.market_data.history_max_lookback_days)
    except BacktestError as exc:
        raise DemoRefused(f"bar history: {exc}") from exc
    return [d.ny_date for d in before]


@dataclass
class Session:
    """One simulated session of the real bot."""

    config_path: Path
    scenario: Scenario
    calendar: SessionCalendar
    day: date
    chart: bool = False  # the demo day: D charts get [market] chart_days older days
    # Sessions between this one and the demo day (0: the demo day); with the place of each
    # history day it seeds the bars' texture, so no bar depends on the calendar date.
    sessions_before: int = 0
    # The days before `day` with bars, never a caller's choice (`history_days`).
    history_days: list[date] = field(init=False)

    def __post_init__(self) -> None:
        self.history_days = history_days(self.calendar, self.day,
                                         config_module.load(self.config_path))

    def world(self, plans: tuple[SymbolPlan, ...],
              listed: tuple[tuple[str, str], ...] = (), start: str | None = None) -> World:
        """The simulated exchange for `plans` from New York time `start` (default
        `bot_start`); `listed` = (symbol, New York time) of symbols the screeners list only
        from that time."""
        s = self.scenario
        listed_from = {symbol: ny(self.day, at) for symbol, at in listed}
        market_day = self.calendar.day(self.day)
        world = World(ny(self.day, start or s.bot_start), market_day, s.half_spread, s.quote_size,
                      s.provider, cash_account(s.buying_power))
        for plan in plans:
            count = len(self.history_days)
            history = [b for k, d in enumerate(self.history_days) for b in textured(flat_bars(
                plan.symbol, self.calendar.day(d), plan.base, s.history_volume), s.texture,
                self.sessions_before + count - k)]
            today = day_bars(plan.symbol, market_day, plan.base, plan.volume, plan.legs, s.wick)
            daily = []
            if self.chart:
                first = self.history_days[0] if self.history_days else self.day
                daily = daily_history(plan.symbol, weekdays_before(first, s.chart_days),
                                      plan.base, s.history_volume * session_minutes(market_day),
                                      s.chart_walk)
            world.add_symbol(plan.symbol, textured(today, s.texture, self.sessions_before),
                             history, (plan.screener,),
                             daily, listed_from.get(plan.symbol))
        return world

    def run(self, world: World) -> int:
        """`tickr run` on `world` until a stop signal (scheduled or Ctrl-C)."""
        def stream_start() -> None:
            world.stream_up = True
            world.feed.transport(True, world.now, "connected")

        def stream_stop() -> None:
            world.stream_up = False

        saved = (cli.RUN_ADAPTERS, cli.NOW, cli.SLEEP, cli.MONOTONIC, cli.NOTIFIER,
                 cli.DISCOVERY_SPAWN, cli.MARKET_FEED)
        cli.RUN_ADAPTERS = lambda cfg, on_error, on_token: cli.RunAdapters(
            world.exchange, world.feed, stream_start, stream_stop)
        cli.NOW, cli.SLEEP, cli.MONOTONIC = world.clock, world.sleep, world.mono
        cli.NOTIFIER = lambda alerts: Notifier()
        cli.DISCOVERY_SPAWN = cli.run_in_place  # the fake clock: no discovery thread
        cli.MARKET_FEED = IdleFeed  # the replay day has no Massive stream
        try:
            return cli.main(["--config", str(self.config_path), "run"])
        finally:
            (cli.RUN_ADAPTERS, cli.NOW, cli.SLEEP, cli.MONOTONIC, cli.NOTIFIER,
             cli.DISCOVERY_SPAWN, cli.MARKET_FEED) = saved


def _stop_self() -> None:
    os.kill(os.getpid(), signal.SIGTERM)


def _stop_at(world: World, when: datetime) -> Callable[[], bool]:
    """Stop the bot at `when`; the returned check says whether it was this stop that ended the
    run. A stop from outside (SIGTERM, or the demo ending its build, Ctrl-C) ends
    the bot's run the same clean way, but earlier: that day is cut short."""
    reached: list[bool] = []

    def stop() -> None:
        reached.append(True)
        _stop_self()

    world.at(when, stop)
    return lambda: bool(reached)


def _command_writer(inbox: Path, world: World, command: DemoCommand) -> Callable[[], None]:
    def write() -> None:
        api.write_command(inbox, api.new_command(command.kind, world.now, COMMAND_SOURCE,
                                                 command.symbol))
    return write


def _demo_day(session: Session, world: World, cfg: config_module.Config,
              log: Callable[[str], None]) -> int:
    """Replay the demo day fast from `bot_start` up to `clock`, then stop the bot there."""
    scenario = session.scenario
    _schedule(session, world, cfg, after=None)
    reached = _stop_at(world, ny(session.day, scenario.clock))
    log(f"demo: session {session.day.isoformat()} (the demo day, up to {scenario.clock})")
    code = session.run(world)
    if code == 0:  # a failing bot is the build's refusal (FixtureRefused), not an interruption
        _require_reached(reached, session, scenario.clock)
    return code


def _require_reached(reached: Callable[[], bool], session: Session, at: str) -> None:
    if not reached():
        raise DemoRefused(f"interrupted: the bot was stopped from outside before {at} on "
                          f"{session.day.isoformat()}; that day is cut short, nothing is stored")


def _schedule(session: Session, world: World, cfg: config_module.Config,
              after: str | None) -> None:
    """Queue the scenario's operator commands and faults (only those after `after`)."""
    scenario = session.scenario
    inbox = cfg.root / cfg.run.data_dir / cfg.api.commands_dir / api.INBOX
    later = (lambda at: True) if after is None else (
        lambda at: time.fromisoformat(at) > time.fromisoformat(after))
    for command in scenario.commands:
        if later(command.at):
            world.at(ny(session.day, command.at), _command_writer(inbox, world, command))
    for fault in scenario.faults:  # one kind so far: STOP_UNVERIFIED, checked by the loader
        if later(fault.at):
            world.at(ny(session.day, fault.at),
                     lambda symbol=fault.symbol: world.exchange.unverify_stops(symbol))


def replay(repo: Path, scenario: Scenario, today: date,
           log: Callable[[str], None]) -> tuple[config_module.Config, date, int]:
    """Build the folder, run the past sessions, then the demo day fast up to `clock` (the bot
    stopped there). Returns the demo's configuration, the demo day and the bot's exit code on
    it. Caller holds the lock."""
    config_path = build_folder(repo, scenario)
    cfg = config_module.load(config_path)
    calendar = SessionCalendar.load((cfg.root / cfg.session.calendar_file).parent)
    days = sessions(calendar, today, len(scenario.past) + 1)
    for n, plans in enumerate((*scenario.past, scenario.today)):
        demo_day = n == len(scenario.past)
        session = Session(config_path, scenario, calendar, days[n], demo_day,
                          len(scenario.past) - n)
        world = session.world(plans, scenario.listed if demo_day else ())
        if demo_day:
            return cfg, session.day, _demo_day(session, world, cfg, log)
        log(f"demo: session {session.day.isoformat()} (past)")
        reached = _stop_at(world, ny(session.day, scenario.past_stop))
        code = session.run(world)
        if code != 0:  # deterministic: building again gives the same, so it is recorded
            raise FixtureRefused(f"the bot ended {session.day} with exit code {code}")
        _require_reached(reached, session, scenario.past_stop)
    raise AssertionError("unreachable: the loop ends on the demo day")


# --- the fixture: the replayed day, built on this Mac, so a start replays nothing --------------

FIXTURE_DIR = "demo-fixture"  # in the repo, beside config/; git-ignored, built where the demo runs
FIXTURE_SUFFIX = ".tar.xz"
# One archive per build, named by the digest of its inputs (`fixture_inputs`): `<digest>.tar.xz`
# holding the data folder and the manifest. Only the latest build is kept.
FIXTURE_NAME = re.compile(r"^[0-9a-f]{64}\.tar\.xz$")
FIXTURE_MANIFEST = "manifest.json"  # inside the archive, beside data/
# `.<name>.partial`: an archive being written (renamed to its name only once checked, deleted
# by the next build if the writer was killed); `<digest>.refused`: the cause a finished build of
# those inputs was refused for, so no start builds them again.
PARTIAL_SUFFIX = ".partial"
REFUSED_SUFFIX = ".refused"
# A build replays into `<root_dir>-build/` under its own lock, so it can run while the demo
# serves from `<root_dir>/`.
BUILD_SUFFIX = "-build"
# Left out of the fixture: regenerated by the bot from the simulated feed (prior-session bars),
# per process (lock), or not needed by the apps (backups).
FIXTURE_SKIP = ("history", "backups", "tickr.lock")
# What the fixture's data FORMAT depends on: the demo itself and the API contract the apps
# read (in the tickr package), and the strategies (in the repo) whose names and versions its
# records carry; the scenario (config/demo.toml) goes in through `fixture_inputs`. The store
# schema is handled by its forward migrations at start. Engine, risk or runtime changes do not
# make it stale.
FIXTURE_CODE = ("demo", "api/contract.py")
FIXTURE_REPO_DIRS = ("strategies",)


class Builder(Protocol):
    """A fixture build running beside the demo (a `tickr demo --build-fixture` process)."""

    def wait(self) -> int: ...

    def terminate(self) -> None: ...


def fixture_inputs(repo: Path, scenario: Scenario) -> str:
    """Digest of what the fixture's records depend on for the apps (see FIXTURE_*): a change
    makes the fixture stale, and `tickr demo` builds a new one."""
    digest = hashlib.sha256(repr(scenario).encode())
    package = Path(cli.__file__).resolve().parent
    named: list[tuple[str, Path]] = []
    for entry in FIXTURE_CODE:
        path = package / entry
        files = [path] if path.is_file() else sorted(path.rglob("*.py"))
        named += [(f"tickr/{f.relative_to(package).as_posix()}", f) for f in files]
    for folder in FIXTURE_REPO_DIRS:
        named += [(f.relative_to(repo).as_posix(), f) for f in sorted((repo / folder).rglob("*"))
                  if f.is_file() and "__pycache__" not in f.parts]
    for name, path in named:
        digest.update(name.encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def fixture_path(repo: Path, inputs: str) -> Path:
    return repo / FIXTURE_DIR / f"{inputs}{FIXTURE_SUFFIX}"


def _tar_filter(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
    parts = Path(info.name).parts
    if len(parts) > 1 and parts[1] in FIXTURE_SKIP:
        return None
    info.mtime, info.uid, info.gid, info.uname, info.gname = 0, 0, 0, "", ""
    return info


def refusal_path(repo: Path, inputs: str) -> Path:
    return repo / FIXTURE_DIR / f"{inputs}{REFUSED_SUFFIX}"


def recorded_refusal(repo: Path, inputs: str) -> str | None:
    """The cause a finished build of these inputs was refused for, or None."""
    try:
        return refusal_path(repo, inputs).read_text("utf-8").strip()
    except FileNotFoundError:
        return None


def build_fixture(repo: Path, scenario: Scenario, today: date,
                  log: Callable[[str], None] = print) -> Path:
    """Replay the past sessions and the demo day up to `clock` with the real bot (in
    `<root_dir>-build/`) and store the result as `demo-fixture/<inputs digest>.tar.xz`; older
    builds are deleted only then. A build stopped from outside stores nothing; a finished build
    that is refused (the day not flat, the bot failing, the start checks refusing the archive)
    stores nothing either, keeps the older builds and records its cause (`FixtureRefused`)."""
    inputs = fixture_inputs(repo, scenario)
    building = replace(scenario, root_dir=scenario.root_dir + BUILD_SUFFIX)
    with running_lock(repo, building):
        folder = repo / FIXTURE_DIR
        folder.mkdir(exist_ok=True)
        for leftover in folder.glob(f".*{PARTIAL_SUFFIX}"):  # a build killed while writing
            leftover.unlink()
        refusal_path(repo, inputs).unlink(missing_ok=True)  # an explicit build tries again
        try:
            cfg, day, code = replay(repo, building, today, log)
            archive = _store_fixture(repo, scenario, inputs, cfg, day, code)
        except FixtureRefused as exc:
            refusal_path(repo, inputs).write_text(f"{exc}\n", "utf-8")
            raise
        for old in folder.iterdir():
            if old != archive and (FIXTURE_NAME.match(old.name)
                                   or old.name.endswith(REFUSED_SUFFIX)):
                old.unlink()
        log(f"demo: fixture {archive} ({archive.stat().st_size} bytes) for {day.isoformat()}")
        return archive


def _store_fixture(repo: Path, scenario: Scenario, inputs: str, cfg: config_module.Config,
                   day: date, code: int) -> Path:
    """Check the replayed day, write its archive under a temporary name, check it exactly as a
    start will (`unpack_fixture`, into a scratch folder), and only then give it its name."""
    if code != 0:
        raise FixtureRefused(f"the bot ended the demo day with exit code {code}")
    data = cfg.root / cfg.run.data_dir
    status = api.read_status(data / cfg.api.status_file)
    if status.positions:
        raise FixtureRefused(f"the demo day is not flat at {scenario.clock} "
                             f"({[p.symbol for p in status.positions]}): the live part "
                             "starts a fresh simulated exchange")
    archive = fixture_path(repo, inputs)
    manifest = json.dumps({"inputs": inputs, "demo_day": day.isoformat(),
                           "clock": scenario.clock, "schema": len(MIGRATIONS),
                           "built_by": "tickr demo"}, indent=2).encode() + b"\n"
    partial = archive.with_name(f".{archive.name}{PARTIAL_SUFFIX}")  # never read by a start
    try:
        with tarfile.open(partial, "w:xz") as tar:
            tar.add(data, arcname=DEMO_DATA_DIR, filter=_tar_filter)
            info = tarfile.TarInfo(FIXTURE_MANIFEST)  # last: an archive without it is refused
            info.size = len(manifest)
            tar.addfile(info, io.BytesIO(manifest))
        with tempfile.TemporaryDirectory(dir=cfg.root) as scratch:
            try:
                unpack_fixture(partial, scenario, Path(scratch) / DEMO_DATA_DIR,
                               cfg, name=archive.name)
            except DemoRefused as exc:
                raise FixtureRefused(f"the start checks refuse the new build: {exc}") from exc
        os.replace(partial, archive)
    finally:
        partial.unlink(missing_ok=True)
    return archive


def read_fixture(archive: Path, scenario: Scenario,
                 name: str | None = None) -> dict[str, object]:
    """The archive's manifest, refused when a start cannot use it. `name`: the name it is
    checked under (default its own; a build checks its temporary file under the final one)."""
    name = name or archive.name
    try:
        with tarfile.open(archive, "r:xz") as tar:
            member = tar.extractfile(FIXTURE_MANIFEST)
            if member is None:
                raise KeyError(FIXTURE_MANIFEST)
            manifest = json.loads(member.read())
    except (OSError, KeyError, ValueError, tarfile.TarError) as exc:
        raise DemoRefused(f"{name} is not a demo fixture: {exc}") from exc
    if f"{manifest.get('inputs')}{FIXTURE_SUFFIX}" != name:
        raise DemoRefused(f"{name} holds the fixture of other inputs")
    if not isinstance(manifest.get("schema"), int) or manifest["schema"] > len(MIGRATIONS):
        raise DemoRefused(f"{name}: its database is newer than this code")
    if manifest.get("clock") != scenario.clock:
        raise DemoRefused(f"{name} ends at {manifest.get('clock')}, not at "
                          f"[demo] clock {scenario.clock}")
    return manifest


def unpack_fixture(archive: Path, scenario: Scenario, data: Path,
                   cfg: config_module.Config, name: str | None = None) -> dict[str, object]:
    """What a start does with an archive: check its manifest, extract its data folder as
    `data`, run the store's normal forward migrations on it (as for real data). Returns the
    manifest; refused (DemoRefused) on any failure. A build runs the same on its new archive."""
    manifest = read_fixture(archive, scenario, name)
    try:
        with tarfile.open(archive, "r:xz") as tar:
            members = [m for m in tar.getmembers() if m.name != FIXTURE_MANIFEST]
            tar.extractall(data.parent, members=members, filter="data")
        Store.open(data / cfg.environment.runs_database_file,
                   busy_timeout_seconds=cfg.run.database_busy_timeout_seconds).close()
    except (OSError, tarfile.TarError, sqlite3.Error, RuntimeError) as exc:
        raise DemoRefused(f"{name or archive.name} cannot be started from: {exc}") from exc
    return manifest


@dataclass(frozen=True)
class Fixture:
    archive: Path
    manifest: dict[str, object]
    current: bool  # built from today's inputs; else a previous build, served while one builds


def find_fixture(repo: Path, scenario: Scenario,
                 log: Callable[[str], None] = print) -> Fixture | None:
    """The build of the current inputs, else the latest usable previous build, else None."""
    current = fixture_path(repo, fixture_inputs(repo, scenario))
    folder = current.parent
    others = sorted((p for p in folder.iterdir() if FIXTURE_NAME.match(p.name) and p != current),
                    key=lambda p: p.stat().st_mtime, reverse=True) if folder.is_dir() else []
    for archive in ([current] if current.is_file() else []) + others:
        try:
            return Fixture(archive, read_fixture(archive, scenario), archive == current)
        except DemoRefused as exc:
            log(f"demo: not using {exc}")
    return None


def _build_in_background(repo: Path) -> Builder:
    """`tickr demo --build-fixture` as a child process: its log lines go to the demo's log, and
    it ends with the demo (same process group: a SIGTERM to the group and Ctrl-C stop both)."""
    return subprocess.Popen([sys.executable, "-m", "tickr.cli", "--config",
                             str(repo / "config" / "bot.toml"), "demo", "--build-fixture"],
                            cwd=repo)


def run_demo(repo: Path, scenario: Scenario, today: date, *, live: bool = True,
             still: bool = False, log: Callable[[str], None] = print,
             start_build: Callable[[Path], Builder] = _build_in_background) -> int:
    """With `live`: start from the fixture (the day up to `clock`, replayed by
    `build_fixture`), serve the API at once on the demo's clock and run the real bot in real
    time from `clock` with the live loop until `live_until` (with `still`: one position bought
    and held instead of the loop, from the same fixture). Without `live`: replay the past
    sessions and the demo day fast up to `clock` (tests, and what the fixture holds). Refused
    before anything is touched while another demo runs on the same folder."""
    if still and not live:
        raise DemoRefused("the still day begins at the clock: there is none without the live part")
    with running_lock(repo, scenario):
        if not live:
            return replay(repo, scenario, today, log)[2]
        return _start_live(repo, scenario, held(scenario) if still else scenario, today, log,
                           start_build)


def _start_live(repo: Path, scenario: Scenario, played: Scenario, today: date,
                log: Callable[[str], None], start_build: Callable[[Path], Builder]) -> int:
    """`scenario` names the fixture; `played` is what runs from its `clock` on."""
    refused = recorded_refusal(repo, fixture_inputs(repo, scenario))
    fixture = find_fixture(repo, scenario, log)
    if fixture is None and refused is not None:
        raise DemoRefused(f"a build of these inputs was refused ({refused}) and there is no "
                          "previous fixture to serve: fix the cause, then run `tickr demo "
                          "--build-fixture`")
    if fixture is None:  # first start on this Mac: nothing to serve yet
        log("demo: no fixture yet: building it first (a few minutes, once; docs/demo.md)")
        build_fixture(repo, scenario, today, log)
        fixture = find_fixture(repo, scenario, log)
        if fixture is None:
            raise AssertionError("unreachable: build_fixture stores a usable fixture")
    config_path = build_folder(repo, scenario)
    cfg = config_module.load(config_path)
    day = date.fromisoformat(str(fixture.manifest["demo_day"]))
    calendar = SessionCalendar.load((cfg.root / cfg.session.calendar_file).parent)
    session = Session(config_path, played, calendar, day, True)
    world = session.world(played.today, played.listed, start=played.clock)
    try:  # bound first: requests queue on the port and are answered in a second or two
        # GET /config shows the demo's copy; the Lab replay stays off as before.
        server = make_server(replace(settings_from_config(cfg), config_file=config_path),
                             world.clock)
    except OSError as exc:
        raise DemoRefused(f"cannot listen on port {cfg.api.port}: {exc}") from exc
    serving: threading.Thread | None = None
    builder: Builder | None = None
    ending = threading.Event()
    try:
        if not fixture.current and refused is not None:
            # Building again gives the same: no rebuild and restart loop.
            log(f"demo: a build of the changed inputs was refused ({refused}): serving the "
                "previous fixture; fix the cause, then run `tickr demo --build-fixture`")
        elif not fixture.current:
            log("demo: the scenario, the demo code, the API contract or a strategy changed: "
                "serving the previous fixture while the new one builds; the demo restarts "
                "onto it")
            builder = start_build(repo)
            threading.Thread(target=_swap_when_built, args=(builder, world, ending, log),
                             daemon=True).start()
        unpack_fixture(fixture.archive, scenario, cfg.root / cfg.run.data_dir,
                       cfg)
        _schedule(session, world, cfg, after=scenario.clock)
        world.at(ny(day, scenario.live_until), _stop_self)
        server.chart.use(world.feed)  # GET /chart serves the simulated world
        serving = threading.Thread(target=server.serve_forever, daemon=True)
        serving.start()
        world.go_live()
        log(f"demo: serving on http://{server.settings.host}:{server.server_port}/ , live "
            f"from New York {scenario.clock} on {day.isoformat()} until {scenario.live_until}"
            "; Ctrl-C stops it")
        return session.run(world)
    finally:
        ending.set()
        if builder is not None:
            builder.terminate()  # a build still running starts again with the next demo
        if serving is not None:
            server.shutdown()
        server.server_close()


def _swap_when_built(builder: Builder, world: World, ending: threading.Event,
                    log: Callable[[str], None]) -> None:
    """When the background build lands, stop the demo cleanly (exit 0): run `tickr demo` again
    and it serves the new fixture within seconds."""
    code = builder.wait()
    if ending.is_set():  # the demo ended first and stopped the build
        return
    if code == 0:
        log("demo: the new fixture is built: restarting onto it")
        world.call_soon(_stop_self)
    else:
        log(f"demo: the fixture build ended with exit code {code}; still serving the previous "
            "fixture (its cause is in the lines above; a refused build is not tried again "
            "until the inputs change)")


def main(repo: Path, scenario_path: Path, *, build: bool = False, record: bool = False,
         still: bool = False) -> int:
    from tickr.demo.scenario import ScenarioError, load

    # Flushed at once: when stdout is a file, and a buffered line would show up only
    # when the process ends (or in the next demo's log), never while it runs.
    def log(line: str) -> None:
        print(line, flush=True)

    try:
        scenario = load(scenario_path)
        if record:
            from tickr.demo.record import record as record_day

            record_day(repo, scenario, ny_date_of(cli.NOW()), log)
            return 0
        if build:
            build_fixture(repo, scenario, ny_date_of(cli.NOW()), log)
            return 0
        return run_demo(repo, scenario, ny_date_of(cli.NOW()), still=still, log=log)
    except (ScenarioError, DemoRefused, config_module.ConfigError, OSError) as exc:
        print(f"demo refused: {exc}", file=sys.stderr)
        return 2
