"""Provisioning the API's first authority checkpoint (api/authsync.py) from one complete
snapshot of tickr-auth's authority. Nothing calls this on its own: a missing checkpoint keeps
every account refused (`uninitialized`) until an explicit provisioning step installs one.

`install` validates the snapshot before taking any lock (the caller fetches it first, with its
own deadline, so no network wait happens under the lock). Then, under the pairing locks that
every sign-in, refresh and pairing of the API takes too (server.py `_pairing_lock`), it checks
again that no file is at the checkpoint's path, reads the revocation floors as they are now, and
publishes the first checkpoint with `authsync.create`: never over an existing or corrupt file,
so of two runs exactly one wins. A snapshot that lists an account below the floor this API
already enforces is refused (`floor_ahead`): tickr-auth would be behind what this side already
enforces, so it is no authority to start from. A running API picks the file up on its next
use and stays stale until it applies a complete snapshot itself.

Where the snapshot comes from, and the evidence that this instance was never enrolled before,
belong to tickr-auth's explicit enrollment operation; this module only installs.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from tickr.api import authsync, revocation

if TYPE_CHECKING:
    from tickr.api.server import ApiSettings

SYNC_OFF = "auth_sync_off"  # [api] auth_sync_enabled is false: nothing to provision
EXISTS = "checkpoint_exists"  # a file is already at the checkpoint's path
FLOORS_UNREADABLE = "floors_unreadable"  # the revocation floors could not be read
FLOOR_AHEAD = "floor_ahead"  # an account's floor here is above the snapshot's version
UNWRITABLE = "checkpoint_unwritable"  # the file could not be written; nothing was published
# The file is published (a running API may already use it) but its directory was not synced:
# check the file is there and sync the folder before relying on it after a power cut.
NOT_DURABLE = "checkpoint_not_durable"


class ProvisionRefused(Exception):
    """`cause` is one of the names above; nothing was written, except with
    `checkpoint_not_durable`, where the file is published."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


def install(settings: ApiSettings, text: str | bytes) -> authsync.Checkpoint:
    """Install the first checkpoint from one complete snapshot body; the checkpoint written,
    or SnapshotError / ProvisionRefused. Every refusal but `checkpoint_not_durable` wrote
    nothing; that one published the file without proving it survives a power cut."""
    from tickr.api.server import _pairing_lock  # the API's one cross-process lock

    sync = settings.auth_sync
    if sync is None:
        raise ProvisionRefused(SYNC_OFF)
    document = authsync.loads(text)
    authsync.parse_snapshot(document)  # out of shape: refused before any lock
    with _pairing_lock(settings):
        path = sync.checkpoint
        if path.exists() or path.is_symlink():
            raise ProvisionRefused(EXISTS)
        try:
            floors = revocation.load(settings.revocation_path)
        except (OSError, revocation.FloorFileError):
            raise ProvisionRefused(FLOORS_UNREADABLE) from None
        checkpoint = authsync.first(document)
        if any(floors.accounts.get(account, 0) > state.version
               for account, state in checkpoint.accounts.items()):
            raise ProvisionRefused(FLOOR_AHEAD)
        try:
            authsync.create(path, checkpoint)
        except authsync.CheckpointExists:
            raise ProvisionRefused(EXISTS) from None
        except authsync.NotDurable:
            raise ProvisionRefused(NOT_DURABLE) from None
        except OSError:
            raise ProvisionRefused(UNWRITABLE) from None
    return checkpoint
