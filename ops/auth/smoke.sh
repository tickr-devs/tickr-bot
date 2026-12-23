#!/bin/sh
# Starts a built tickr-auth image the way the server runs it (read-only root, its own user, a
# fresh store volume, the snapshot socket's folder in the API's group) with throwaway keys made
# inside the container, and checks that it serves: the store is created at the current schema,
# an off route (emailed codes) answers 404 and a wrong Host 421. Run by CI's auth-image job:
# ops/auth/smoke.sh <image>. No key leaves the container.
set -eu
image="$1"
volume="tickr-auth-smoke-$$"
# The API's group, owner group of the snapshot socket ([sync] reader_gid).
sync_gid=$(python3 -c 'import sys, tomllib; print(tomllib.load(open(sys.argv[1], "rb"))["sync"]["reader_gid"])' config/auth.toml)
docker volume create "$volume" >/dev/null
trap 'docker volume rm -f "$volume" >/dev/null' EXIT
docker run --rm --read-only --tmpfs /tmp --network none --cap-drop ALL \
  --security-opt no-new-privileges -v "$volume:/app/data-auth" \
  --group-add "$sync_gid" --tmpfs "/run/tickr-auth-sync:mode=2770,gid=$sync_gid" "$image" sh -eu -c '
    python -m tickr.auth --config /app/config/auth.toml new-grant-key --out /tmp/key >/dev/null
    python -m tickr.auth --config /app/config/auth.toml new-data-key --version 1 --out /tmp/data >/dev/null
    TICKR_AUTH_GRANT_KEY=$(cat /tmp/key) TICKR_AUTH_DATA_KEY=$(cat /tmp/data) \
      TICKR_AUTH_REVOKE_TOKEN=$(python -c "import secrets; print(secrets.token_hex(32))") \
      python -m tickr.auth --config /app/config/auth.toml serve 2>/tmp/serve.log &
    python - <<PY
import http.client, sqlite3, stat, os, sys, time
from tickr.auth import config, store
cfg = config.load("/app/config/auth.toml")
def ask(host):
    for _ in range(50):
        try:
            conn = http.client.HTTPConnection(cfg.server.listen_host, cfg.server.listen_port, timeout=2)
            conn.request("POST", cfg.server.path_prefix + "/email/request", b"{}",
                         {"Host": host, "Content-Type": "application/json"})
            return conn.getresponse().status
        except OSError:
            time.sleep(0.2)
    sys.exit("tickr-auth did not start: " + open("/tmp/serve.log").read()[-500:])
assert ask(cfg.server.hosts[0]) == 404, "the emailed-code route should be off as shipped"
assert ask("elsewhere.invalid") == 421, "a wrong Host should be misdirected"
path = cfg.database_path
version = sqlite3.connect(path).execute("PRAGMA user_version").fetchone()[0]
assert version == store.SCHEMA_VERSION, version
assert stat.S_IMODE(os.stat(path).st_mode) == 0o600, oct(os.stat(path).st_mode)
assert os.getuid() != 0
print("tickr-auth smoke: serving, schema", version, "uid", os.getuid())
PY
'
