"""The credentials worker (docs/broker-keys.md), `python -m tickr.broker.keyprocess`, each command
with `--config` (default config/bot.toml):

- `serve`: run the worker;
- `new-keys --out <file>`: write its three secrets, a JSON object of variable name to value, to a
  new 0600 file, never to the terminal;
- `public-key`: print the public key the site pins (not a secret);
- `set-up <environment>`: make the first key state, which says that no key is connected, and the
  folder of the sealed keys. Once per environment: a state that was lost is never made again
  here, because its count of generations is lost with it;
- `move-in <environment> --account-ending <digits>`: with `serve` stopped and no key connected:
  take the key the bot's env file holds (read from standard input) into the sealed store, checked
  with the broker as a key from the site is. The account is named by the last digits of its number,
  because the bot may trade another one than the file says (broker/choice.py). Prints no part of
  the key. The env file is not changed, so an older release still starts with it.

It runs under an account of its own, listens on no port and is the only
process that holds the key which opens what the site sealed.

One `KeyDesk` per environment that takes keys from the site: its socket answers the API on a
thread, and `round` runs every `[broker_keys] loop_seconds` and does what no request may cause
directly: ask Webull about a key being checked, finish a removal, end a change the bot has shown
to run, and keep the bot's handover file equal to the key state.

A round that fails is logged by its type only and tried again. What it leaves is always a
pending change, with entries closed.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import os
import secrets
import signal
import socket
import sys
import threading
import time
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tickr import version
from tickr.api import signin
from tickr.api.brokergrant import Rules
from tickr.broker import keyreport
from tickr.broker.enrollment import (
    AttemptBook,
    AttemptState,
    Candidate,
    EnrollmentConfigError,
    EnrollmentRefused,
    Validator,
)
from tickr.broker.keyentry import EnvelopeRefused, Opener, new_private_key
from tickr.broker.keyhandover import Handover, HandoverRefused, Names
from tickr.broker.keysocket import KeyServer, KeySocketRules
from tickr.broker.keystate import KeyState, KeyStateRefused
from tickr.broker.keystore import KEY_BYTES, KeyStoreRefused, SealedKeyStore
from tickr.broker.keyworker import KeyWorker
from tickr.config import Config, ConfigError, key_variables, load
from tickr.localsocket import LocalSocketError

# What a command ends with in one line; each carries a plain cause and no secret.
REFUSALS = (ConfigError, EnrollmentConfigError, EnrollmentRefused, EnvelopeRefused, HandoverRefused,
            KeyStateRefused, KeyStoreRefused, LocalSocketError, signin.KeyFileError, OSError)
DIGEST_KEY_BYTES = 32  # HMAC-SHA256 with a key as long as its output (RFC 2104)
SECRET_FILE_MODE = 0o600
STORE_FOLDER_MODE = 0o700  # `SealedKeyStore` refuses a wider one


class Shelf:
    """The sealed store and the bot's handover file as the worker's one `KeyStore`: a key counts
    as stored once the bot's next start can read it too. So a bot that sees a new generation
    committed and restarts finds that key, never the one before. `KeyWorker` calls it under its
    lock, one call at a time."""

    def __init__(self, store: SealedKeyStore, handover: Handover) -> None:
        self._store = store
        self._handover = handover
        self._shown: int | None = None  # what the handover file holds; None = not known

    def put(self, generation: int, candidate: Candidate, account_id: str,
            token: str | None) -> None:
        self._store.put(generation, candidate, account_id, token)
        self.show(generation)

    def keep_only(self, generation: int) -> None:
        self._store.keep_only(generation)

    def show(self, generation: int) -> None:
        """Hand over this key; 0 takes the handed one back."""
        if generation == self._shown:
            return
        self._shown = None  # until done
        if generation == 0:
            self._handover.withdraw()
        else:
            self._handover.give(generation, self._store.get(generation))
        self._shown = generation


class KeyDesk:
    """One environment's worker with what it reads and writes beside the socket."""

    def __init__(self, environment: str, worker: KeyWorker, state: KeyState, shelf: Shelf,
                 report_dir: Path, report_max_age: timedelta) -> None:
        self.environment = environment
        self.worker = worker
        self._state = state
        self._shelf = shelf
        self._report_dir = report_dir
        self._max_age = report_max_age

    def round(self, now: datetime) -> None:
        self.worker.poll(now)
        report = keyreport.read(self._report_dir, self.environment, now, self._max_age)
        self.worker.advance_removal(
            lambda change: report is not None and report.issued == change and report.flat)
        self.hand_over()
        record = self._state.read()
        if record.pending is not None and self._runs(record.generation, report):
            self.worker.adopted(record.generation)

    def hand_over(self) -> None:
        """Make the bot's next start read the committed key. Also the first thing after a boot:
        the folder is in memory. It also puts back the old key after a choice that failed."""
        self.worker.show(self._shelf.show)

    @staticmethod
    def _runs(generation: int, report: keyreport.KeyReport | None) -> bool:
        """Whether the bot shows that the committed key is the one in use. No key is in use once
        no bot reports one: one that still ran the old key would, within the report's age."""
        if generation == 0:
            return report is None or report.generation == 0
        return report is not None and report.generation == generation and report.account_read


def secret(name: str, length: int | None = None) -> bytes:
    """The base64 value of the variable `name`; a refusal names the variable only."""
    try:
        value = base64.b64decode(os.environ.get(name, ""), validate=True)
    except (binascii.Error, ValueError):
        value = b""
    if not value or (length is not None and len(value) != length):
        raise ConfigError(f"{name} is not set to a usable value")
    return value


def _grant_key(path: Path) -> signin.PublicKey:
    try:
        return signin.load_key(path.read_text("ascii"))
    except UnicodeDecodeError:
        raise signin.KeyFileError(f"{path.name} is not a PEM text file") from None


def build(config: Config, validators: Callable[[str, Candidate], Validator],
          log: Callable[[str], None] = sys.stderr.write) -> list[tuple[KeyDesk, KeyServer]]:
    """A desk and its server for each environment that takes keys from the site."""
    keys = config.broker_keys
    names = [n for n, e in config.environments.items() if e.credential_state_file]
    if not names or not keys.grant_key_file:
        raise ConfigError("no environment takes broker keys from the site: name its "
                          "credential_state_file and [broker_keys] grant_key_file")
    if not config.api.web_signin_issuer:
        raise ConfigError("[api] web_signin_issuer must name the broker grants' issuer")
    opener = Opener(secret(keys.private_key_variable))
    data_key, digest_key = (secret(keys.data_key_variable, KEY_BYTES),
                            secret(keys.digest_key_variable, DIGEST_KEY_BYTES))
    grant_key = _grant_key(version.CODE_ROOT / keys.grant_key_file)
    return [_desk(config, name, opener, data_key, digest_key, grant_key, validators, log)
            for name in names]


def _desk(config: Config, name: str, opener: Opener, data_key: bytes, digest_key: bytes,
          grant_key: signin.PublicKey, validators: Callable[[str, Candidate], Validator],
          log: Callable[[str], None]) -> tuple[KeyDesk, KeyServer]:
    keys, env = config.broker_keys, config.environments[name]
    state = KeyState(Path(env.credential_state_file), name)
    store = SealedKeyStore(Path(keys.store_dir) / name, name, data_key)
    book = AttemptBook(
        lambda candidate: validators(name, candidate),
        lambda _owner, _environment: state.read().generation or None,
        pending_seconds=keys.approve_seconds, choose_seconds=keys.choose_seconds,
        handle_bytes=keys.handle_bytes, shown_digits=keys.shown_digits, digest_key=digest_key)
    rules = Rules(config.api.web_signin_issuer, keys.grant_audience,
                  frozenset(config.api.remote_signin_accounts), frozenset({name}),
                  keys.grant_max_lifetime_seconds, keys.read_grant_max_lifetime_seconds,
                  config.api.remote_signin_clock_skew_seconds)
    handover = Handover(Path(keys.handover_dir), name, Names(*key_variables(config, name)),
                        keys.reader_uid)
    shelf = Shelf(store, handover)
    worker = KeyWorker(name, opener=opener, grant_key=grant_key, rules=rules, book=book,
                       state=state, store=shelf)
    server = KeyServer(KeySocketRules(
        keys.socket_dir, f"{name}.sock", keys.reader_uid, keys.reader_uid,
        keys.answer_timeout_seconds, keys.socket_backlog, keys.max_request_bytes), worker, log)
    return KeyDesk(name, worker, state, shelf, Path(keys.report_dir),
                   timedelta(seconds=keys.report_max_age_seconds)), server


def run(desks: list[tuple[KeyDesk, KeyServer]], stop: threading.Event, seconds: float,
        log: Callable[[str], None] = sys.stderr.write) -> None:
    """Rounds until `stop`. The handover comes before the sockets, so after a boot a bot that
    waits for its key waits for no request."""
    for desk, _ in desks:
        desk.hand_over()
    for _, server in desks:
        server.start()
    try:
        while not stop.is_set():
            for desk, _ in desks:
                try:
                    desk.round(datetime.now(UTC))
                except Exception as exc:  # noqa: BLE001 - its text may hold broker or file detail
                    log(f"broker keys: a round failed ({type(exc).__name__})\n")
            stop.wait(seconds)
    finally:
        for _, server in desks:
            server.stop()


def new_keys(config: Config, out: Path) -> None:
    keys = config.broker_keys
    values = {keys.private_key_variable: new_private_key(),
              keys.data_key_variable: secrets.token_bytes(KEY_BYTES),
              keys.digest_key_variable: secrets.token_bytes(DIGEST_KEY_BYTES)}
    fd = os.open(out, os.O_CREAT | os.O_EXCL | os.O_WRONLY, SECRET_FILE_MODE)
    with os.fdopen(fd, "w", encoding="ascii") as target:
        json.dump({name: base64.b64encode(v).decode("ascii") for name, v in values.items()},
                  target)


def set_up(config: Config, environment: str) -> None:
    env = config.environments.get(environment)
    if env is None or not env.credential_state_file:
        raise ConfigError(f"[environments.{environment}] names no credential_state_file")
    # The folder says that the environment was set up, also when its state is lost and no key is
    # stored; a set-up that fails leaves none and can be run again.
    folder = Path(config.broker_keys.store_dir) / environment
    try:
        folder.mkdir(mode=STORE_FOLDER_MODE)
    except FileExistsError:
        raise ConfigError(f"{environment} was set up already") from None
    try:
        KeyState(Path(env.credential_state_file),
                 environment).create()
    except BaseException:
        folder.rmdir()
        raise


def key_in(lines: Iterable[str], names: tuple[str, str]) -> Candidate:
    """The app key and secret under `names` in an env file as tickr-infra's `tickr-secrets` writes
    it: NAME='value' lines. Every other line is passed over; a refusal names a variable only."""
    found: dict[str, str] = {}
    for line in lines:
        name, _, value = line.rstrip("\n").partition("=")
        if name not in names:
            continue
        if name in found or len(value) <= len("''") or value[0] != "'" or value[-1] != "'":
            raise ConfigError(f"{name} is not one NAME='value' line")
        found[name] = value[1:-1]
    for name in names:
        if name not in found:
            raise ConfigError(f"{name} is not in the env file")
    return Candidate(found[names[0]], found[names[1]])


def move_in(config: Config, environment: str, ending: str, env_file: Iterable[str],
            validators: Callable[[str, Candidate], Validator],
            say: Callable[[str], None] = print,
            sleep: Callable[[float], None] = lambda seconds: time.sleep(seconds)) -> int:
    """Take the env file's key into the sealed store; returns its generation. The change is then
    pending, as after a choice on the site, until a bot started with it has read the account."""
    keys = config.broker_keys
    owners = config.api.remote_signin_accounts
    if len(owners) != 1:
        raise ConfigError("[api] remote_signin_accounts must name exactly one owner of the key")
    if not (ending.isalnum() and len(ending) == keys.shown_digits):
        raise ConfigError(f"give the last {keys.shown_digits} characters of the account number")
    desks = {desk.environment: (desk, server) for desk, server in build(config, validators)}
    if environment not in desks:
        raise ConfigError(f"[environments.{environment}] names no credential_state_file")
    desk, server = desks[environment]
    if _served(server.path):
        raise ConfigError("the worker is running: stop it first, one process writes the key state")
    candidate = key_in(env_file, key_variables(config, environment)[:2])
    view = desk.worker.check_moved(owners[0], candidate, datetime.now(UTC))
    if view.state is AttemptState.PENDING:
        say("checking the key with the broker; if the broker's app asks, approve it there")
    while view.state is AttemptState.PENDING:
        sleep(keys.loop_seconds)
        view = desk.worker.moved(owners[0], datetime.now(UTC))
    if view.state is not AttemptState.VALID:
        raise EnrollmentRefused(view.cause or f"the check ended {view.state.value}")
    named = [choice for choice in view.choices if choice.label.endswith(f" {ending}")]
    if len(named) != 1:
        raise EnrollmentRefused(f"{len(named)} of the key's accounts end in {ending}: "
                                + ", ".join(choice.label for choice in view.choices))
    return desk.worker.select_moved(owners[0], view.attempt_id, named[0].handle,
                                    datetime.now(UTC))


def _served(path: Path) -> bool:
    """Whether a worker answers on this socket; a file one left behind refuses the connection."""
    with socket.socket(socket.AF_UNIX) as door:
        try:
            door.connect(str(path))
        except (FileNotFoundError, ConnectionRefusedError):
            return False
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tickr.broker.keyprocess")
    parser.add_argument("--config", type=Path, default=Path("config/bot.toml"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve")
    commands.add_parser("new-keys").add_argument("--out", type=Path, required=True)
    commands.add_parser("public-key")
    commands.add_parser("set-up").add_argument("environment")
    move = commands.add_parser("move-in")
    move.add_argument("environment")
    move.add_argument("--account-ending", required=True)
    args = parser.parse_args(argv)
    try:
        config = load(args.config)
        if args.command == "new-keys":
            new_keys(config, args.out)
            print(f"wrote the worker's secrets to {args.out} (0600)")
        elif args.command == "public-key":
            print(Opener(secret(config.broker_keys.private_key_variable)).public_key())
        elif args.command == "set-up":
            set_up(config, args.environment)
            print(f"{args.environment}: no broker key is connected yet")
        elif args.command == "move-in":
            generation = move_in(config, args.environment, args.account_ending, sys.stdin,
                                 _webull(config))
            print(f"{args.environment}: the key is stored as generation {generation}; a bot "
                  "started with it ends the change")
        else:
            _serve(config)
    except REFUSALS as refused:
        print(f"broker keys: {refused}", file=sys.stderr)
        return 1
    return 0


def _webull(config: Config) -> Callable[[str, Candidate], Validator]:
    from tickr.broker.webull import key_check  # the SDK side, only where a key is checked

    return lambda name, candidate: key_check(config, name, candidate)


def _serve(config: Config) -> None:
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda _number, _frame: stop.set())
    run(build(config, _webull(config)), stop, config.broker_keys.loop_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
