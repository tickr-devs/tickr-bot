"""The operator's stop marker: a file the bot writes when it obeys a stop-bot command.

While it exists the bot does not start: preflight fails with its own cause, and `tickr run`
refuses. A start refused only by the marker raises no failure alert; the watchdog's
`operator-hold` reminds of it once a trading day. Nothing removes it but the operator, with Start
in the apps or `tickr clear-stop` (both through `clear`). So a stop from the app sticks across
every scheduled start until the operator decides to trade again.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from tickr.api import contract
from tickr.config import Config


def path(config: Config) -> Path:
    return config.root / config.run.data_dir / config.runtime.stop_marker_file


def write(config: Config, command_id: str, at: datetime) -> None:
    """Durable (temp file + fsync + rename) before the command is journaled done."""
    contract.write_atomic(path(config), json.dumps(
        {"command_id": command_id, "stopped_at": contract.format_time(at)}) + "\n")


def since(config: Config) -> datetime | None:
    """When the operator stopped the bot; None without a marker or when it does not say."""
    try:
        return contract.parse_time(json.loads(path(config).read_text("utf-8"))["stopped_at"])
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def describe(config: Config) -> str | None:
    """None when no marker exists; otherwise one line saying what stopped the bot. An unreadable
    marker still counts as present: its existence is what blocks the start."""
    marker = path(config)
    try:
        text = marker.read_text("utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"stop marker {marker} present but unreadable ({type(exc).__name__})"
    try:
        body = json.loads(text)
        what = f"command {body['command_id']} at {body['stopped_at']}"
    except (ValueError, TypeError, KeyError):
        what = "unrecognized content"
    return (f"stopped by an operator stop-bot command ({what}); run `tickr clear-stop` "
            "to allow starts again")


def clear(marker: Path, inbox: Path | None) -> tuple[bool, list[str]]:
    """Allow starts again: whether there was a marker, and the command ids of the stop-bots
    withdrawn from the inbox. A waiting stop-bot never expires (`contract.HELD_KINDS`), so the
    next start would obey it and stop again; it goes first, so a failure (OSError) leaves the
    marker in force. `inbox` None: a bot is running and reads its inbox itself."""
    withdrawn = contract.withdraw_stops(inbox) if inbox is not None else []
    existed = marker.exists()
    marker.unlink(missing_ok=True)
    return existed, withdrawn
