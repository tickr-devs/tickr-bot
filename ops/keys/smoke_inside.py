"""The part of smoke.sh that runs in the container, under the worker's account."""

import json
import os
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

from tickr import config as config_module
from tickr import version

SECRETS = Path("/tmp/secrets.json")
WORKER = [sys.executable, "-m", "tickr.broker.keyprocess", "--config"]
WAIT_SECONDS, STEP_SECONDS = 20, 0.2

shipped = version.CODE_ROOT / "config" / "bot.toml"  # as the server's worker reads it
config = config_module.load(shipped)
keys = config.broker_keys
state = Path(config.environments["sandbox"].credential_state_file)
# The shared folders take their group and setgid bit from the mount above them.
for folder, mode in ((keys.store_dir, 0o700), (keys.state_dir, 0o755), (keys.socket_dir, 0o750),
                     (keys.handover_dir, 0o750), (keys.report_dir, 0o755)):
    Path(folder).mkdir(mode)

subprocess.run([*WORKER, shipped, "new-keys", "--out", SECRETS], check=True)
os.environ.update(json.loads(SECRETS.read_text("ascii")))
subprocess.run([*WORKER, shipped, "set-up", "sandbox"], check=True)
served = subprocess.Popen([*WORKER, shipped, "serve"])
try:
    door = Path(keys.socket_dir) / "sandbox.sock"
    until = time.monotonic() + WAIT_SECONDS
    while not door.is_socket() and served.poll() is None and time.monotonic() < until:
        time.sleep(STEP_SECONDS)
    assert door.is_socket() and served.poll() is None, "the worker did not start"
    assert door.stat().st_gid == keys.reader_uid and not door.stat().st_mode & stat.S_IRWXO
    record = json.loads(state.read_text("utf-8"))
    assert (record["generation"], record["pending"]) == (0, None), record
    assert list(Path(keys.handover_dir).iterdir()) == []
    with socket.socket(socket.AF_UNIX) as stranger:  # the worker's own account is not the API's
        stranger.settimeout(WAIT_SECONDS)
        stranger.connect(str(door))
        stranger.shutdown(socket.SHUT_WR)
        assert stranger.recv(1) == b"", "the worker answered another account"
finally:
    served.terminate()
assert served.wait(WAIT_SECONDS) == 0, "the worker did not stop cleanly"
print("credentials worker smoke: serving, uid", os.getuid())
