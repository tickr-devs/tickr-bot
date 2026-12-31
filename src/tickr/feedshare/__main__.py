"""`python -m tickr.feedshare <command>` (each takes `--config`, default config/feed-share.toml):

- `serve`: run the shared feed; refused while `[server] enabled` is false, or when Massive's key
  or a bot's token is missing.
- `new-token --out <file>`: write a new bot token to a new 0600 file, never to the terminal.
"""

from __future__ import annotations

import argparse
import logging
import os
import secrets
import signal
import sys
import threading
from pathlib import Path

from websockets.sync.client import connect

from tickr.feedshare import config
from tickr.feedshare.hub import Hub
from tickr.feedshare.server import FeedServer

DEFAULT_CONFIG = Path("config/feed-share.toml")
SECRET_FILE_MODE = 0o600


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tickr.feedshare")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve")
    new = commands.add_parser("new-token")
    new.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        cfg = config.load(args.config)
        if args.command == "new-token":
            try:
                fd = os.open(args.out, os.O_CREAT | os.O_EXCL | os.O_WRONLY, SECRET_FILE_MODE)
                with os.fdopen(fd, "w") as out:
                    # two hex characters a byte, rounded up to a whole byte
                    out.write(secrets.token_hex((cfg.bots.min_token_chars + 1) // 2) + "\n")
            except OSError as exc:  # an existing file is never overwritten
                raise config.ConfigError(f"--out {args.out}: not written "
                                         f"({exc.strerror or type(exc).__name__})") from exc
            print(f"wrote a new token to {args.out} (0600)")
            return 0
        if not cfg.server.enabled:
            raise config.ConfigError("[server] enabled is false: the shared feed is off")
        config.secret(cfg.massive.api_key_variable)
        tokens = config.tokens(cfg)
    except config.ConfigError as exc:
        print(f"tickr-feed: {exc}", file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # the library's own lines name each connection; this service logs the bots by name
    logging.getLogger("websockets").setLevel(logging.WARNING)
    stop = threading.Event()
    hub = Hub(cfg, connect)
    server = FeedServer(cfg, hub, tokens).bind()

    def end(_signal: int, _frame: object) -> None:
        stop.set()
        # shutdown waits for serve_forever, which runs in this very thread
        threading.Thread(target=server.shutdown, name="feed-stop", daemon=True).start()

    signal.signal(signal.SIGTERM, end)
    signal.signal(signal.SIGINT, end)
    upstream = threading.Thread(target=hub.run, args=(stop,), name="feed-upstream", daemon=True)
    upstream.start()
    server.serve_forever()
    upstream.join(cfg.massive.read_wait_seconds)
    return 0


if __name__ == "__main__":
    sys.exit(main())
