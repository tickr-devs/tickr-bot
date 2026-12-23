#!/bin/sh
# Starts the credentials worker from a built bot image the way the server runs it (read-only root,
# an account of its own, folders of its own) with throwaway secrets made inside the container, and
# checks that it serves: its state says no key is connected, its socket belongs to the bot's group
# and answers no other account, and nothing is handed over. Run by CI's docker-image job:
# ops/keys/smoke.sh <image>. The secrets never leave the container.
set -eu
image="$1"
keys_uid=1502 # any uid but the image user's
bot_uid=1500  # [broker_keys] reader_uid
docker run --rm --read-only --network none --cap-drop ALL --security-opt no-new-privileges \
  --user "$keys_uid:$keys_uid" --workdir /tmp --tmpfs /tmp \
  --tmpfs "/srv/tickr-keys:uid=$keys_uid,gid=$keys_uid,mode=0755" \
  --tmpfs "/run/tickr-keys:uid=$keys_uid,gid=$bot_uid,mode=2755" \
  --mount "type=bind,source=$(cd "$(dirname "$0")" && pwd)/smoke_inside.py,target=/smoke_inside.py,readonly" \
  "$image" python /smoke_inside.py
