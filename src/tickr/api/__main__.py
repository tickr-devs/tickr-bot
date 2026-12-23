"""Run the local API: `python -m tickr.api [--config config/bot.toml] [serve|pair|devices|revoke|
auth-sync-enroll|auth-sync-status]`.

`serve` opens the local port and, when `[api] remote_hosts_file` names a host, the phone-facing
`[api] remote_port` (a paired device's bearer token always required). `pair --name <device>`
leaves a pairing link with a one-time code in a 0600 file under data_dir for the owner to move to
the device; the device redeems the code once, at POST /pair on the remote port, for its own token,
beside the devices already paired (one of the same name is replaced; `local` and `simulator`
are the bot's own names and refused). `devices` lists the paired devices and
`revoke --name <device>` revokes one and drops its push tokens. Only SHA-256 digests are kept;
nothing secret is printed.

`auth-sync-enroll --challenge` asks tickr-auth for one operator challenge and prints it with its
expiry as one JSON line (not secret: the operator signs a grant for it on the operator's own
machine). `auth-sync-enroll --grant-stdin` then reads that grant from standard input (never an
argument, so it stays out of process lists and command records), sends it once for this API's
enrollment and installs its snapshot as the first authority checkpoint (api/authprovision.py
`enroll`). It prints only the outcome and the SHA-256 of tickr-auth's claim id, and each refusal
says what it did to the claim: nothing spent (run it again once the cause is fixed), possibly
or certainly spent (never run it again; resolve it through recovery, docs/auth.md), or
`checkpoint_not_durable` (installed: check the file and sync its folder). `auth-sync-status`
prints the installed checkpoint's deployment, generation, revision, account count, distrust and
digest as one JSON line (read only, no account ids).

With `[chart] massive_enabled` GET /chart reads its bars through the chart feed process
(`python -m tickr.chartfeed`, tickr/chartfeed.py), which holds the chart's Massive client: this
process, the one that faces the network, holds no market-data credential and builds no such
client.
While the feed has not started GET /chart answers 503 "starting"; while it is off, 503 with its
cause.

At its start `serve` checks which credential variables it holds (names only): any at all (its
container gets none) raise the `api-credentials-unexpected` alert (the alerts feed file) and a
line in its log naming them; the API still serves. Its compose service is then stale or edited:
deploy the release's compose.yaml again (docs/deploy-server.md).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import sys
import threading
import time
from collections.abc import Callable, Mapping
from datetime import date
from pathlib import Path

from tickr import config as config_module
from tickr.api import authpoll, authprovision, authsync, contract
from tickr.api.devices import DeviceFileError, ReservedName, valid_name
from tickr.api.revoke import make_revoke_server
from tickr.api.server import (
    BUILD_DAY,
    WARM_ERRORS,
    ApiServer,
    ApiSettings,
    bind_push_tokens,
    list_devices,
    make_remote_server,
    make_server,
    pair,
    pair_simulator,
    revoke_device,
    settings_from_config,
    unpair_simulator,
)
from tickr.chartfeed import FEED_NOT_READY, FeedSource
from tickr.runtime.alerts import (
    ALERT_TITLE,
    FEED,
    Alerter,
    AlertKind,
    AlertOutcome,
    Channels,
    FeedNotifier,
    Notifier,
    feed_path,
)
from tickr.runtime.push_tokens import StoreError

SECONDS_PER_MINUTE = 60
# The cause while the chart feed has not written its state yet (tickr.chartfeed).
CHART_STARTING = FEED_NOT_READY


def attach_chart_source(server: ApiServer, cfg: config_module.Config) -> FeedSource | None:
    """Give GET /chart its source when `[chart] massive_enabled`: the chart feed process
    (tickr.chartfeed), which alone holds the chart's Massive client. This process builds no such
    client and holds no market-data credential. While the feed is off or
    starting, GET /chart answers 503 with the cause the feed states."""
    if not cfg.chart.massive_enabled:
        return None
    source = FeedSource.from_config(cfg)
    server.chart.use(source)
    return source


def unexpected_credentials(cfg: config_module.Config,
                           environ: Mapping[str, str]) -> tuple[str, ...]:
    """NAMES of the credential variables set in `environ`: the API job is given none (the
    chart's Massive client lives in the chart feed, tickr.chartfeed)."""
    return tuple(sorted(name for name in config_module.credential_variables(cfg)
                        if environ.get(name)))


def _api_notifier(cfg: config_module.Config) -> Notifier | None:
    """The alerts feed file only: the API runs without any credential variable, so it has no
    Telegram token or chat id (the alert is also a line in api.log and on stderr)."""
    return Channels((), ((FEED, FeedNotifier(feed_path(cfg.root, cfg.run.data_dir, cfg.alerts))),))


def authority_alert(server: ApiServer, text: str) -> None:
    """One `auth-authority` alert from the poller's thread, under the API's alert lock like
    every other caller of its alerter. Earlier sends are settled first, so a finished send of
    the same text suppresses it only for `[alerts] dedupe_window_seconds`, never for the life of
    the process; a change is never dropped, as each standing text carries its own time
    (`authpoll.Poller.check_standing`). Every outcome is logged. Raises what the alerter
    raises."""
    alerter = server.alerter
    if alerter is None:
        return
    with server.alert_lock:
        outcomes = [*alerter.completed(), alerter.alert(AlertKind.AUTH_AUTHORITY, text),
                    *alerter.completed()]
    _log_outcomes(outcomes)


def _log_outcomes(outcomes: list[AlertOutcome]) -> None:
    for outcome in outcomes:
        body = outcome.journal_body()
        print(f"tickr api: alert {body['kind']} {body['delivery']}"
              + (f" ({body['error']})" if body["error"] else ""), file=sys.stderr)


def auth_alert(cfg: config_module.Config,
               notifier: Callable[[config_module.Config], Notifier | None] = _api_notifier,
               ) -> Callable[[str], None]:
    """The remote port's `remote-auth-blocked` alert (ApiServer.auth_alert): its channels run in
    the background, so the request never waits for them; each outcome is one line in api.log.
    The text names the client address and the budget, never a token or code."""
    alerter = Alerter(cfg.alerts, f"{ALERT_TITLE} {cfg.environment_name}", notifier(cfg))
    lock = threading.Lock()  # request threads share one alerter

    def send(text: str) -> None:
        with lock:
            _log_outcomes([*alerter.completed(),
                           alerter.alert(AlertKind.REMOTE_AUTH_BLOCKED, text)])

    return send


def check_credentials(cfg: config_module.Config, environ: Mapping[str, str] = os.environ,
                      notifier: Callable[[config_module.Config], Notifier | None] = _api_notifier,
                      ) -> threading.Thread | None:
    """Alert `api-credentials-unexpected` when the API holds a credential variable its job must
    not give it. The alert is sent in a daemon thread (returned) so serving never waits for it;
    each outcome is one line in api.log. Names only, never a value."""
    names = unexpected_credentials(cfg, environ)
    if not names:
        return None
    text = (f"the API holds {', '.join(names)}, which its container must not get: deploy the "
            "release's compose.yaml again (docs/deploy-server.md, The API holds no Webull "
            "credential)")
    print(f"tickr api: {AlertKind.API_CREDENTIALS_UNEXPECTED.value}: {text}", file=sys.stderr)
    alerter = Alerter(cfg.alerts, f"{ALERT_TITLE} {cfg.environment_name}", notifier(cfg))

    def send() -> None:
        _log_outcomes([alerter.alert(AlertKind.API_CREDENTIALS_UNEXPECTED, text),
                       *alerter.flush()])

    thread = threading.Thread(target=send, name="credentials-alert", daemon=True)
    thread.start()
    return thread


def build_day(settings: ApiSettings, day: date, today: date) -> int:
    """`python -m tickr.api build-day`: the warm of past day `day` (its answers and bars index
    written to disk, api/settled.py), run by the serving API as a child process so the parse's
    memory goes back to the system when this process ends. Binds no socket and holds no
    credential. 0 when built, 1 when the day's files could not be read (the cause type only)."""
    # Its own limit too: the serving API stops it at the same time, but a child whose API
    # stopped first ends here (SIGALRM's default action) instead of running on.
    signal.alarm(settings.past_day_build_timeout_seconds)
    server = ApiServer(settings, listen=False)
    started = time.monotonic()
    try:
        server.warm_past_day(day, today)
    except WARM_ERRORS as exc:
        print(f"api build-day {day.isoformat()}: {type(exc).__name__}", file=sys.stderr)
        return 1
    finally:
        server.server_close()
    print(f"api build-day {day.isoformat()}: built in {time.monotonic() - started:.1f} s",
          file=sys.stderr)
    return 0


AUTH_SYNC_ENROLL = "auth-sync-enroll"
AUTH_SYNC_STATUS = "auth-sync-status"


def _digest(claim: str | None) -> str:
    """The claim id's SHA-256 (hex): what the operator compares, never the claim itself."""
    return hashlib.sha256((claim or "").encode("ascii")).hexdigest()

def _claim_advice(exc: authprovision.ProvisionRefused) -> str:
    """What the operator does next, by what the refusal did to tickr-auth's claim."""
    if exc.cause == authprovision.NOT_DURABLE:
        return (f"The checkpoint is installed under claim sha256 {_digest(exc.claim)}, but "
                "its folder was not synced: check the file is there and sync the folder. Do "
                "not run this again.")
    if exc.claim_state == authprovision.UNTOUCHED:
        return "No claim was spent; fix the cause and run it again."
    if exc.claim is not None:
        return (f"tickr-auth spent claim sha256 {_digest(exc.claim)} on this request. Do not "
                "run this again: resolve it through recovery (docs/auth.md).")
    if exc.claim_state == authprovision.SPENT:
        return ("tickr-auth already holds a claim for this API from an earlier request. Do not "
                "run this again: resolve it through recovery (docs/auth.md).")
    return ("The request was sent; tickr-auth may have spent this API's claim. Do not run this "
            "again: resolve it through recovery (docs/auth.md).")


def auth_sync_challenge(settings: ApiSettings) -> int:
    """`auth-sync-enroll --challenge`: 0 with the challenge printed, 1 when refused."""
    try:
        got = authprovision.challenge(settings)
    except authprovision.ProvisionRefused as exc:
        print(f"auth-sync-enroll refused: {exc.cause}", file=sys.stderr)
        print(_claim_advice(exc), file=sys.stderr)
        return 1
    print(json.dumps({"challenge": got.challenge, "expires_at": got.expires_at}))
    return 0


def auth_sync_enroll(settings: ApiSettings, grant: str) -> int:
    """`auth-sync-enroll --grant`: 0 when installed, 1 when refused (the cause and, once a
    request was sent, the claim's state)."""
    try:
        enrolled = authprovision.enroll(settings, grant)
    except authprovision.ProvisionRefused as exc:
        print(f"auth-sync-enroll refused: {exc.cause}", file=sys.stderr)
        print(_claim_advice(exc), file=sys.stderr)
        return 1
    print(f"auth-sync-enroll: installed checkpoint revision {enrolled.checkpoint.revision} "
          f"(claim sha256 {_digest(enrolled.claim)}); the API applies it on its next use.")
    return 0


def auth_sync_status(settings: ApiSettings) -> int:
    """`auth-sync-status`: the installed checkpoint as one JSON line (no account ids), read only;
    0 when read (also when there is none), 1 when sync is off or the file is unreadable. The
    operator compares it with tickr-auth's `enrollment-status` after an enrollment."""
    sync = settings.auth_sync
    if sync is None:
        print("auth-sync-status: [api] auth_sync_enabled is false", file=sys.stderr)
        return 1
    try:
        checkpoint = authsync.load(sync.checkpoint)
    except (authsync.SnapshotError, OSError) as exc:
        print(f"auth-sync-status: {authsync.UNREADABLE}: {type(exc).__name__}", file=sys.stderr)
        return 1
    if checkpoint is None:
        print(json.dumps({"checkpoint": False, "deployment": sync.deployment}))
        return 0
    print(json.dumps({"checkpoint": True, "deployment": sync.deployment,
                      "generation": checkpoint.generation, "revision": checkpoint.revision,
                      "accounts": len(checkpoint.accounts),
                      "distrusted": checkpoint.distrusted, "digest": checkpoint.digest}))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tickr.api")
    parser.add_argument("--config", type=Path, default=Path("config/bot.toml"),
                        help="path to bot.toml")
    parser.add_argument("command", nargs="?",
                        choices=("serve", "pair", "devices", "revoke", "pair-simulator",
                                 "unpair-simulator", BUILD_DAY, AUTH_SYNC_ENROLL,
                                 AUTH_SYNC_STATUS),
                        default="serve",
                        help="serve the API (default), pair a device, list the paired devices, "
                             "revoke one, or give the iOS Simulator on this Mac its own token "
                             "(unpair-simulator revokes it), or install the first authority "
                             "checkpoint from tickr-auth (auth-sync-enroll, once), or show it "
                             "(auth-sync-status, read-only)")
    parser.add_argument("--name", help="the device to pair or revoke (pair, revoke)")
    enrolling = parser.add_mutually_exclusive_group()
    enrolling.add_argument("--challenge", action="store_true",
                           help="ask tickr-auth for an operator challenge (auth-sync-enroll)")
    enrolling.add_argument("--grant-stdin", action="store_true",
                           help="read the operator's signed grant from standard input, one "
                                "line (auth-sync-enroll); never a command-line argument")
    parser.add_argument("--day", type=date.fromisoformat,
                        help="the past New York date to build (build-day, run by the API)")
    parser.add_argument("--today", type=date.fromisoformat,
                        help="the serving API's New York date (build-day)")
    args = parser.parse_args(argv)
    if args.command == BUILD_DAY and (args.day is None or args.today is None
                                      or args.day >= args.today):
        parser.error(f"{BUILD_DAY} needs --day before --today")
    if (args.command == AUTH_SYNC_ENROLL) != (args.challenge or args.grant_stdin):
        parser.error(f"{AUTH_SYNC_ENROLL} takes exactly one of --challenge or --grant-stdin, "
                     "and only it")
    if args.command in ("pair", "revoke") and (args.name is None or not valid_name(args.name)):
        parser.error(f"{args.command} needs --name: letters, digits, space, dot, dash and "
                     "underscore, starting and ending with a letter or digit")
    try:
        cfg = config_module.load(args.config)
        settings = settings_from_config(cfg, args.config)
        if args.command == "pair":
            link_file = pair(settings, args.name)
        if args.command == "devices":
            paired = list_devices(settings)
        if args.command == "revoke":
            revoked = revoke_device(settings, args.name)
        if args.command == "pair-simulator":
            token_file = pair_simulator(settings)
        if args.command == "unpair-simulator":
            unpair_simulator(settings)
        if args.command == BUILD_DAY:
            return build_day(settings, args.day, args.today)
        if args.command == AUTH_SYNC_STATUS:
            return auth_sync_status(settings)
        if args.command == AUTH_SYNC_ENROLL:
            if args.challenge:
                return auth_sync_challenge(settings)
            return auth_sync_enroll(settings, sys.stdin.readline().strip())
    except ReservedName as exc:
        print(f"{exc}.", file=sys.stderr)
        return 2
    except StoreError as exc:  # revoked all the same; only the push tokens are kept
        print(f"The token is revoked, but its push tokens could not be dropped: {exc}; delete "
              "that file (each app registers again at its next launch).", file=sys.stderr)
        return 1
    except config_module.ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    except (DeviceFileError, OSError) as exc:
        print(f"the paired devices are unreadable: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if args.command == "devices":
        if not paired:
            print("No device is paired; run `python -m tickr.api pair --name <device>`.")
        for device in paired:
            last = "never" if device.last_used_at is None \
                else contract.format_time(device.last_used_at)
            print(f"{device.name}\tpaired {contract.format_time(device.created_at)}\t"
                  f"last used {last}")
        return 0
    if args.command == "revoke":
        if not revoked:
            print(f"No device is named {args.name!r}; `devices` lists them.", file=sys.stderr)
            return 1
        print(f"The token of {args.name!r} is revoked; the other devices are unchanged.")
        return 0
    if args.command == "pair-simulator":
        print("The iOS Simulator has a new token of its own; the phone's token is unchanged.\n"
              f"It is in {token_file} (readable by you only) with the address it opens. Put\n"
              "that path in apps/ios/Config/Local.xcconfig as TICKR_SIMULATOR_TOKEN_FILE; a\n"
              "Simulator build reads it at launch.")
        return 0
    if args.command == "unpair-simulator":
        print("The iOS Simulator's token is revoked; the phone's token is unchanged.")
        return 0
    if args.command == "pair":
        minutes = settings.pairing_code_ttl_seconds // SECONDS_PER_MINUTE
        print(f"Started pairing {args.name!r}; the devices already paired keep working (one\n"
              f"named {args.name!r} keeps its token until this code is redeemed, then loses it).\n"
              f"The pairing link is in {link_file} (readable by you only). It holds a one-time\n"
              f"code, valid for {minutes} min and for one device only; the API must be running.\n"
              "Move it to the iPhone by AirDrop and open it there, or paste it in Settings >\n"
              "Pair with Mac. Once the phone has paired, the link is worthless and the API\n"
              "deletes the file.")
        return 0
    try:
        check_credentials(cfg)
    except config_module.ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    server = make_server(settings, warm=True)
    try:
        bound = bind_push_tokens(settings)
    except (OSError, DeviceFileError, StoreError) as exc:
        print(f"api: push tokens not bound to their sign-ins ({type(exc).__name__}); a "
              "signed-in app gets pushes again once it registers", file=sys.stderr)
    else:
        if bound:
            print(f"api: {bound} push token(s) bound to the sign-in holding their device",
                  file=sys.stderr)
    # risk-command-used: shared by the remote listener made below.
    server.alerter = Alerter(cfg.alerts, f"{ALERT_TITLE} {cfg.environment_name}",
                             _api_notifier(cfg))
    print(f"tickr api on http://{settings.host}:{server.server_port}/", file=sys.stderr)
    remote = None
    if settings.remote_hosts:
        remote = make_remote_server(server)
        remote.auth_alert = auth_alert(cfg)
        threading.Thread(target=remote.serve_forever, daemon=True).start()
        print(f"tickr api for the phone on http://{settings.host}:{remote.server_port}/ "
              "(bearer token required; point tailscale serve here)", file=sys.stderr)
    revoker = make_revoke_server(server)
    if revoker is not None:
        threading.Thread(target=revoker.serve_forever, daemon=True).start()
        print(f"tickr api revoke listener on http://{settings.host}:{revoker.server_port}/ "
              "(tickr-auth only, never behind a proxy)", file=sys.stderr)
    poller = None
    if server.reconciler is not None and settings.auth_sync is not None:
        poller = authpoll.Poller(server.reconciler, settings.auth_sync,
                                 alert=lambda text: authority_alert(server, text))
        poller.start()
        print(f"tickr api reconciles with tickr-auth every {settings.auth_sync.poll_seconds} s",
              file=sys.stderr)
    attach_chart_source(server, cfg)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if poller is not None:
            poller.stop()
        if revoker is not None:
            revoker.shutdown()
            revoker.server_close()
        if remote is not None:
            remote.shutdown()
            remote.server_close()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
