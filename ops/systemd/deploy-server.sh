#!/bin/sh
# Install the Tickr systemd units on a Linux server, and only while the bot is flat.
#
#   deploy-server.sh COMMIT [ETC_DIR [DATA_DIR]]
#
#   COMMIT    the release: a full commit of main (40 lowercase hex characters), the tag of the
#             release image <registry>/tickr-bot:<COMMIT> (.github/workflows/server-image.yml)
#   ETC_DIR   absolute folder of the host files copied to the server (no clone is needed or
#             used): bot.toml and compose.yaml (ops/docker/compose.yaml of COMMIT); ports.env
#             and limits.env are installed here (default /srv/tickr/etc)
#   DATA_DIR  absolute host data folder mounted as the containers' data folder
#             (default /srv/tickr/data)
#
# Every Python step runs inside the release image (`docker run --rm --pull never`), never on the
# host: the server has no clone, no virtualenv and no GitHub credential (docs/deploy-server.md,
# "Server files").
#
# Order: (a) refuse a COMMIT that is not 40 lowercase hex characters (bad-commit); (b) read only
# TICKR_IMAGE_REPOSITORY from /srv/tickr/etc/registry.env (written by the server's user-data,
# also read by tickr-image-pull; never sourced here, no other line is used or printed) and
# refuse when the file or the variable is missing (registry-unknown); (c) refuse unless the
# image $TICKR_IMAGE_REPOSITORY:COMMIT is already on this host (`docker image inspect`;
# image-missing): this script never pulls, the host helper `tickr-image-pull COMMIT` does; the
# registry address (it holds the AWS account id) is never printed; (d) refuse unless ETC_DIR and
# DATA_DIR are absolute (path-not-absolute) and ETC_DIR holds bot.toml and compose.yaml
# (config-missing, compose-missing); (d2) refuse unless ETC_DIR is owned by the service
# user and its primary group (tickr:tickr on the server) with mode 700 (etc-dir-unsafe) and
# bot.toml and compose.yaml there are owned the same way with mode 644 (etc-file-unsafe): an
# exact check, never fixed here; (0) refuse unless DATA_DIR is an existing folder (never
# created here) and a mount point (the data disk is in fstab with nofail: an unmounted disk
# leaves an empty folder on the root disk, and a bot started there has no state; the units also
# carry RequiresMountsFor=DATA_DIR); (1) refuse unless the data folder's owner uid:gid is the
# release image's runtime user (`id -u` and `id -g` in a throwaway container of the image,
# entrypoint replaced, no network, no mount: no job, no broker, no env file read), so the
# containers can write the bind-mounted data folder, and unless the service user is that same
# uid:gid (service-user-mismatch: the units, as the service user, must take requests from the
# control folder the image's user owns); (1b) refuse unless ETC_DIR/compose.yaml is
# byte for byte the copy the release image carries at /app/ops/docker/compose.yaml
# (compose-mismatch: the host copy must come from COMMIT); (1c) refuse
# unless /srv/tickr/etc/aws.env, written by every server's user-data, is there and readable
# (server-unknown, also when its TICKR_SERVER_SUFFIX is no name: without it this server cannot be
# told from the first); on a further user's server (that suffix is not empty) refuse unless ETC_DIR/bot.toml is byte for byte what
# `tickr.serverconfig <name>` in the release image prints (config-mismatch: with the first server's
# file this bot would take the first server's sign-ins); (2) render the units, ports.env and
# limits.env with `render-systemd --image --compose` in a throwaway container of the image (no
# network; bot.toml and compose.yaml mounted read-only, compose.yaml at its own host path; only
# a scratch folder, owned by the image's user, is writable) and refuse unless the rendered
# limits.env names the release image; (2b) once broker keys are entered on the site, refuse unless
# the credentials worker's folders have their owners and modes (keys-folder-unsafe); (3) prove flat with a fresh read-only broker read and the
# database: `require-flat` runs in a throwaway container of the image with the image's own
# entrypoint (it sources the env file, mounted read-only, as for a real job), host networking
# (the broker read) and the data folder mounted read-write (the database is read read-only, but
# the broker's token folder lives there and SQLite's WAL needs its shared-memory file), exactly
# the mounts the jobs get; it never sends an order and any doubt refuses, nothing installed;
# (4) refuse on a restart or start request left in the control folder (it would restart or
# start the bot the moment its path unit starts), then create only the control folder under the
# verified mount (owned by the image's uid:gid, mode 700) and its compose lock file, and take
# that lock (held until 5b); (4b) refuse while the bot container runs (bot-running; it would keep
# the previous release's image; bot-state-unknown when compose cannot say); (5) install the files
# (all or nothing); (5b) remove a stopped bot container (`docker compose rm -f bot`, without -s:
# never a running one), so the next Start or scheduled start creates it from the new release
# (bot-container-not-removed: systemd is then not reloaded and nothing is enabled); (5c) migrate
# the database to the new release's schema in a throwaway container of the image (no network, no
# env file; bot.toml read-only, the data folder read-write), still under the lock, so the API
# reads the days older releases wrote (database-not-migrated: systemd is then not reloaded and
# nothing is enabled); (5d) recreate a running watchdog container from the new release
# (`docker compose up -d watchdog`, still under the lock; a stopped one is left to its timer;
# watchdog-state-unknown, watchdog-not-recreated: systemd is then not reloaded and nothing is
# enabled; a recreated one that is not running: watchdog-not-running, or whose restart policy
# is not unless-stopped: watchdog-restart-policy),
# and reload systemd; (6) enable the timers, the restart and start request watches, the API, the chart feed and the watchdog's start at boot; (7) refuse unless
# systemd then reports tickr-watchdog.service enabled (watchdog-not-enabled). The bot is
# never started or stopped here.
#
# Overrides (names only): TICKR_UNITS_DIR (default /etc/systemd/system), TICKR_SYSTEMCTL
# (default systemctl), TICKR_DOCKER (default docker), TICKR_ENV_FILE_HOST (default
# /run/tickr/env), TICKR_SERVICE_USER (default tickr: the units' User=), TICKR_MOUNTPOINT (default mountpoint),
# TICKR_DEPLOY_HOLD (default /run/tickr-deploying, the path the timed units check),
# TICKR_REGISTRY_FILE (default /srv/tickr/etc/registry.env), TICKR_AWS_FILE (default
# /srv/tickr/etc/aws.env). This script never reads the env file,
# prints the environment or traces the shell (docs/deploy-server.md).
set -eu

if [ "$#" -lt 1 ] || [ "$#" -gt 3 ]; then
  echo "usage: $0 COMMIT [ETC_DIR [DATA_DIR]]" >&2
  exit 2
fi
commit=$1
etc=${2:-/srv/tickr/etc}
data=${3:-/srv/tickr/data}
user=${TICKR_SERVICE_USER:-tickr}
units_dir=${TICKR_UNITS_DIR:-/etc/systemd/system}
systemctl=${TICKR_SYSTEMCTL:-systemctl}
docker=${TICKR_DOCKER:-docker}
mountpoint=${TICKR_MOUNTPOINT:-mountpoint}
hold=${TICKR_DEPLOY_HOLD:-/run/tickr-deploying}
config="$etc/bot.toml"
compose="$etc/compose.yaml"
env_file=${TICKR_ENV_FILE_HOST:-/run/tickr/env}

if ! printf '%s\n' "$commit" | grep -Eqx '[0-9a-f]{40}'; then
  echo "refused: bad-commit: the release commit must be 40 lowercase hex characters (the image tag); nothing was changed" >&2
  exit 1
fi
registry_file=${TICKR_REGISTRY_FILE:-/srv/tickr/etc/registry.env}
if [ ! -f "$registry_file" ] || ! registry=$(sed -n 's/^TICKR_IMAGE_REPOSITORY=//p' "$registry_file"); then
  echo "refused: registry-unknown: $registry_file is missing or unreadable; nothing was changed" >&2
  exit 1
fi
if [ -z "$registry" ] || [ "$(printf '%s\n' "$registry" | wc -l)" -ne 1 ] \
    || ! printf '%s\n' "$registry" | grep -Eqx '[a-z0-9][a-z0-9.-]*(:[0-9]+)?/[a-z0-9][a-z0-9._/-]*'; then
  echo "refused: registry-unknown: $registry_file has no single unquoted TICKR_IMAGE_REPOSITORY=<registry>/<repository> line; nothing was changed" >&2
  exit 1
fi
image="$registry:$commit"  # never printed: the registry address holds the AWS account id
if ! "$docker" image inspect "$image" >/dev/null 2>&1; then
  echo "refused: image-missing: the release image of $commit (TICKR_IMAGE_REPOSITORY in $registry_file) is not on this host (pull it first: tickr-image-pull $commit); nothing was changed" >&2
  exit 1
fi

case "$etc" in /*) ;; *)
  echo "refused: path-not-absolute: ETC_DIR $etc must be an absolute path; nothing was changed" >&2
  exit 1 ;;
esac
case "$data" in /*) ;; *)
  echo "refused: path-not-absolute: DATA_DIR $data must be an absolute path; nothing was changed" >&2
  exit 1 ;;
esac
if [ ! -f "$config" ]; then
  echo "refused: config-missing: $config is not a file (copied to the server, docs/deploy-server.md); nothing was changed" >&2
  exit 1
fi
if [ ! -f "$compose" ]; then
  echo "refused: compose-missing: $compose is not a file (ops/docker/compose.yaml of $commit, copied to the server); nothing was changed" >&2
  exit 1
fi

# ETC_DIR is the service user's alone (mode 700) and its two host files are the service user's,
# readable, never writable by anyone else (mode 644): checked exactly, never fixed here (no
# chmod, no chown). A symlink shows mode 777 and is refused too.
if ! owner_uid=$(id -u "$user") || ! owner_gid=$(id -g "$user"); then
  echo "refused: service-user-unknown: cannot read the uid and gid of the service user $user; nothing was changed" >&2
  exit 1
fi
if [ "$(stat -c '%u:%g %a' "$etc")" != "$owner_uid:$owner_gid 700" ] || [ -L "$etc" ]; then
  echo "refused: etc-dir-unsafe: $etc must be owned by $user:$(id -gn "$user") with mode 700 (it is $(stat -c '%U:%G %a' "$etc")); fix it by hand, docs/deploy-server.md; nothing was changed" >&2
  exit 1
fi
for f in "$config" "$compose"; do
  if [ "$(stat -c '%u:%g %a' "$f")" != "$owner_uid:$owner_gid 644" ] || [ -L "$f" ]; then
    echo "refused: etc-file-unsafe: $f must be owned by $user:$(id -gn "$user") with mode 644 (it is $(stat -c '%U:%G %a' "$f")); fix it by hand, docs/deploy-server.md; nothing was changed" >&2
    exit 1
  fi
done

if [ ! -d "$data" ] || [ -L "$data" ]; then
  echo "refused: data-missing: $data is not an existing folder (it is never created here); nothing was changed" >&2
  exit 1
fi
if ! "$mountpoint" -q "$data"; then
  echo "refused: data-not-mounted: $data is not a mount point (is the data disk mounted?); nothing was changed" >&2
  exit 1
fi

image_id() { # id -u or id -g of the image's runtime user, in a throwaway container
  "$docker" run --rm --pull never --cap-drop ALL --security-opt no-new-privileges \
    --network none --entrypoint id "$image" "$1"
}
if ! image_uid=$(image_id -u) || ! image_gid=$(image_id -g); then
  echo "refused: image-user-unknown: cannot read the image's runtime uid and gid; nothing was changed" >&2
  exit 1
fi
if ! data_owner=$(stat -c %u:%g "$data"); then
  echo "refused: data-owner-unknown: cannot read the owner of $data; nothing was changed" >&2
  exit 1
fi
if [ "$data_owner" != "$image_uid:$image_gid" ]; then
  echo "refused: data-owner-mismatch: $data is owned by $data_owner but the image runs as $image_uid:$image_gid (the release image runs as the server's tickr account, ops/aws/bot service_uid); nothing was changed" >&2
  exit 1
fi
# The units run as the service user, and the control folder (mode 700) is the image user's: if the
# two differ, tickr-bot-restart.service cannot take a request and restarts stop silently.
if [ "$owner_uid:$owner_gid" != "$image_uid:$image_gid" ]; then
  echo "refused: service-user-mismatch: the service user $user is $owner_uid:$owner_gid but the image runs as $image_uid:$image_gid (both must be the server's tickr account, ops/aws/bot service_uid); nothing was changed" >&2
  exit 1
fi

# compose.yaml is a host copy (the server has no clone): it must be the one the release image
# was built with, which the image carries at /app/ops/docker/compose.yaml. Any difference, or an
# image that cannot show its copy, refuses.
image_compose="$(mktemp)"
if ! "$docker" run --rm --pull never --cap-drop ALL --security-opt no-new-privileges \
    --network none --entrypoint cat "$image" \
    /app/ops/docker/compose.yaml > "$image_compose" || ! cmp -s "$image_compose" "$compose"; then
  rm -f "$image_compose"
  echo "refused: compose-mismatch: $compose is not the compose.yaml of the release image of $commit (copy ops/docker/compose.yaml of $commit, docs/deploy-server.md); nothing was changed" >&2
  exit 1
fi
rm -f "$image_compose"

# A further user's server runs the release's bot.toml with its own values (config/servers). The
# first server has no suffix, and its aws.env may be older than the variable. The file itself is on
# every server: without it this one cannot be told from the first.
aws_file=${TICKR_AWS_FILE:-/srv/tickr/etc/aws.env}
suffix=""
if [ ! -f "$aws_file" ] || ! suffix=$(sed -n 's/^TICKR_SERVER_SUFFIX=//p' "$aws_file"); then
  echo "refused: server-unknown: $aws_file is missing or unreadable (the server's bootstrap writes it); nothing was changed" >&2
  exit 1
fi
if [ -n "$suffix" ]; then
  if [ "$(printf '%s\n' "$suffix" | wc -l)" -ne 1 ] \
      || ! printf '%s\n' "$suffix" | grep -Eqx -- '-[a-z][a-z0-9-]*'; then
    echo "refused: server-unknown: TICKR_SERVER_SUFFIX in $aws_file is not a dash and a server name; nothing was changed" >&2
    exit 1
  fi
  own_config="$(mktemp)"
  if ! "$docker" run --rm --pull never --cap-drop ALL --security-opt no-new-privileges \
      --network none --entrypoint python "$image" -m tickr.serverconfig "${suffix#-}" \
      > "$own_config" || ! cmp -s "$own_config" "$config"; then
    rm -f "$own_config"
    echo "refused: config-mismatch: $config is not what tickr.serverconfig ${suffix#-} prints in the release image of $commit (docs/deploy-server.md, A further user's server); nothing was changed" >&2
    exit 1
  fi
  rm -f "$own_config"
fi

# render-systemd in the release image: the templates come from the image (/app/ops/systemd),
# bot.toml and compose.yaml from ETC_DIR (read-only), the output goes to a scratch folder that
# only the image's user may write.
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
if ! chown "$image_uid:$image_gid" "$scratch"; then
  echo "refused: cannot give the scratch folder to the image's user; nothing was changed" >&2
  exit 1
fi
if ! "$docker" run --rm --pull never --cap-drop ALL --security-opt no-new-privileges \
    --network none --entrypoint python \
    --mount "type=bind,source=$config,target=/app/config/bot.toml,readonly" \
    --mount "type=bind,source=$compose,target=$compose,readonly" \
    --mount "type=bind,source=$scratch,target=/out" \
    "$image" -m tickr.runtime --config /app/config/bot.toml render-systemd \
    --compose "$compose" --etc "$etc" --env-file "$env_file" --data "$data" \
    --user "$user" --image "$image" --out /out >/dev/null; then
  echo "refused: render-systemd failed in the release image; run it by hand to read the cause (docs/deploy-server.md); nothing was changed" >&2
  exit 1
fi
if ! grep -qxF "TICKR_IMAGE=$image" "$scratch/limits.env"; then
  echo "refused: the rendered limits.env does not name the release image of $commit; nothing was changed" >&2
  exit 1
fi

# require-flat in the release image, with the mounts and network of the jobs (compose.yaml). Once
# broker keys are entered on the site the key comes from the credentials worker's handover, as for
# the bot.
key_files=$(sed -n 's/^TICKR_KEY_FILES=//p' "$scratch/limits.env")
set --
if [ -n "$key_files" ]; then
  limit() { sed -n "s/^$1=//p" "$scratch/limits.env"; }
  # While keys came from the env file Docker made each missing folder as root's (compose.yaml,
  # "Broker keys"), and those exist now: checked exactly, never fixed here (tickr-infra's
  # tickr-keys-setup sets them). The worker's account is the owner of the key state.
  keys_uid=$(stat -c %u "$(limit TICKR_KEYS_STATE)") || keys_uid=0
  case "$keys_uid" in 0|"$image_uid")
    echo "refused: keys-folder-unsafe: $(limit TICKR_KEYS_STATE) must belong to the credentials worker's account (run tickr-keys-setup, docs/broker-keys.md); nothing was changed" >&2
    exit 1 ;;
  esac
  for want in "$(limit TICKR_KEYS_STATE) $keys_uid:$keys_uid 755" \
      "$(limit TICKR_KEYS_SOCKET) $keys_uid:$image_gid 2750" \
      "$(limit TICKR_KEYS_HANDOVER) $keys_uid:$image_gid 2750" \
      "$(limit TICKR_KEYS_REPORT) $image_uid:$image_gid 755"; do
    if [ "$(stat -c '%n %u:%g %a' "${want%% *}")" != "$want" ]; then
      echo "refused: keys-folder-unsafe: ${want%% *} must be owned by ${want#* } (uid:gid mode; run tickr-keys-setup, docs/broker-keys.md); nothing was changed" >&2
      exit 1
    fi
  done
  key_folder=$(dirname "${key_files%%,*}")  # all in one folder
  key_names=$(limit TICKR_KEY_NAMES)
  key_state=$(limit TICKR_KEYS_STATE)
  set -- -e "TICKR_KEY_FILES=$key_files" -e "TICKR_KEY_NAMES=$key_names" \
    --mount "type=bind,source=$key_folder,target=$key_folder,readonly" \
    --mount "type=bind,source=$key_state,target=$key_state,readonly"
fi
if ! "$docker" run --rm --pull never --cap-drop ALL --security-opt no-new-privileges \
    --network host -e TICKR_ENV_FILE=/run/tickr/env "$@" \
    --mount "type=bind,source=$config,target=/app/config/bot.toml,readonly" \
    --mount "type=bind,source=$env_file,target=/run/tickr/env,readonly" \
    --mount "type=bind,source=$data,target=/app/data" \
    "$image" python -m tickr.runtime --config /app/config/bot.toml require-flat; then
  echo "refused: the bot is not proven flat (see the require-flat line above); nothing was changed" >&2
  exit 1
fi

# The request watches (tickr-bot-restart.path, tickr-bot-start.path) fire as soon as they start
# if a request is already there: never install over one. The folder of the requests (one folder
# for both) is created here only.
request=$(sed -n 's/^PathExists=//p' "$scratch/tickr-bot-restart.path")
if [ -z "$request" ]; then
  echo "refused: the rendered tickr-bot-restart.path names no request file; nothing was installed" >&2
  exit 1
fi
start_request=$(sed -n 's/^PathExists=//p' "$scratch/tickr-bot-start.path")
if [ -z "$start_request" ]; then
  echo "refused: the rendered tickr-bot-start.path names no request file; nothing was installed" >&2
  exit 1
fi
if [ -e "$request" ]; then
  echo "refused: a bot restart request is waiting at $request; read it, remove it, deploy again" >&2
  exit 1
fi
if [ -e "$start_request" ]; then
  echo "refused: a bot start request is waiting at $start_request; read it, remove it, deploy again" >&2
  exit 1
fi
control=$(dirname "$request")
if [ "$(dirname "$control")" != "$data" ]; then
  echo "refused: the request folder $control is not directly under $data; nothing was installed" >&2
  exit 1
fi
if [ "$(dirname "$start_request")" != "$control" ]; then
  echo "refused: the start request $start_request is not in the request folder $control; nothing was installed" >&2
  exit 1
fi
# Only the control folder is created, under the verified mount, owned by the image's user.
install -d -m 700 -o "$image_uid" -g "$image_gid" "$control"
# Every environment's Webull token folder, named in limits.env: the API container hides each
# under an empty tmpfs, and Docker would create a missing mount target itself, owned by root,
# where the bot could then not write its token. Created here, owned by the image's user, when
# missing; one that is a link or not a folder is refused.
active_token_dir=$(sed -n 's/^TICKR_TOKEN_DIR=//p' "$scratch/limits.env")
other_token_dir=$(sed -n 's/^TICKR_OTHER_TOKEN_DIR=//p' "$scratch/limits.env")
for name in "$active_token_dir" "$other_token_dir"; do
  case $name in
    ""|.|..|*/*|*[!A-Za-z0-9._-]*) echo "refused: token-dir-unsafe: the rendered limits.env names no token folder or one that is not one plain folder name; nothing was installed" >&2; exit 1 ;;
  esac
  if [ -L "$data/$name" ] || { [ -e "$data/$name" ] && [ ! -d "$data/$name" ]; }; then
    echo "refused: token-dir-unsafe: $data/$name is a link or not a folder; nothing was installed" >&2
    exit 1
  fi
  if [ ! -d "$data/$name" ]; then
    install -d -m 700 -o "$image_uid" -g "$image_gid" "$data/$name"
  fi
done
# The backtest's folder, named in limits.env, which the backtest-ai service mounts alone: created
# here for the same reason, refused when it is a link or not a folder.
backtest_dir=$(sed -n 's/^TICKR_BACKTEST_DIR=//p' "$scratch/limits.env")
case $backtest_dir in
  ""|.|..|*/*|*[!A-Za-z0-9._-]*) echo "refused: backtest-dir-unsafe: the rendered limits.env names no backtest folder or one that is not one plain folder name; nothing was installed" >&2; exit 1 ;;
esac
if [ -L "$data/$backtest_dir" ] || { [ -e "$data/$backtest_dir" ] && [ ! -d "$data/$backtest_dir" ]; }; then
  echo "refused: backtest-dir-unsafe: $data/$backtest_dir is a link or not a folder; nothing was installed" >&2
  exit 1
fi
if [ ! -d "$data/$backtest_dir" ]; then
  install -d -m 700 -o "$image_uid" -g "$image_gid" "$data/$backtest_dir"
fi
# The compose lock the restart and start units hold around their compose command (render-systemd
# names it compose.lock in the control folder): created once, never replaced (a unit may hold it).
lock="$control/compose.lock"
if [ ! -e "$lock" ]; then
  install -m 600 -o "$image_uid" -g "$image_gid" /dev/null "$lock"
fi
# Hold the compose lock from here to the removal of a stopped bot container: no start, restart
# or scheduled start runs compose on the bot in between (each waits for the lock).
exec 9<"$lock"
if ! flock 9; then
  echo "refused: compose-lock-failed: cannot take the compose lock $lock; nothing was installed" >&2
  exit 1
fi
# compose with the paths it interpolates: limits.env (the rendered one until it is installed),
# bot.toml and the env file by path only.
bot_compose() { # LIMITS_ENV COMMAND...
  env_limits=$1
  shift
  TICKR_CONFIG_HOST="$config" TICKR_ENV_FILE_HOST="$env_file" \
    "$docker" compose --env-file "$env_limits" -f "$compose" -p tickr --profile jobs "$@"
}
# A running bot keeps the image it was started from: after it ends, Start would start its
# stopped container as it is, the previous release. Flat is not enough: refuse while the bot
# container runs, before anything is installed.
if ! running=$(bot_compose "$scratch/limits.env" ps --status running -q bot); then
  echo "refused: bot-state-unknown: cannot read whether the bot container runs (read the docker line above); nothing was installed" >&2
  exit 1
fi
if [ -n "$running" ]; then
  echo "refused: bot-running: the bot container runs (it would keep the previous release's image); deploy after it has ended; nothing was installed" >&2
  exit 1
fi

# Install all or nothing: stage every file as a hidden temp file inside its target folder (a
# copy that fails removes the staged files and installs nothing), then rename each into place
# (same folder, so each rename is atomic). Only then is systemd told to reload.
staged=""
cleanup_staged() { for f in $staged; do rm -f "$f"; done; }
stage() { # SOURCE TARGET_DIR
  tmp="$2/.tickr-stage.$$.$(basename "$1")"
  staged="$staged $tmp"
  cp "$1" "$tmp" || { cleanup_staged; echo "refused: copy to $2 failed; nothing was installed" >&2; exit 1; }
}
for f in "$scratch"/tickr-*.service "$scratch"/tickr-*.timer "$scratch"/tickr-*.path; do
  stage "$f" "$units_dir"
done
for f in "$scratch"/ports.env "$scratch"/limits.env; do stage "$f" "$etc"; done
for tmp in $staged; do
  target=$(dirname "$tmp")/$(basename "$tmp" | sed "s/^\.tickr-stage\.$$\.//")
  mv -f "$tmp" "$target"
done
# A stopped bot container keeps the image it was created from, and the start unit's
# `up -d --no-recreate` would start it as it is: remove a stopped one now that limits.env names
# the new release, so the next Start or scheduled start creates the container from it.
# `rm -f` without -s removes only service containers that are not running (compose
# pkg/compose/remove.go, Remove: it inspects each container and keeps those whose
# State.Running is true); a running bot was refused above, under the same lock.
# Still under the compose lock taken before the running-bot check.
if ! bot_compose "$etc/limits.env" rm -f bot; then
  echo "refused: bot-container-not-removed: a stopped bot container of the previous release could not be removed (read the docker line above; Start would run that container as it is); the new units, ports.env and limits.env are in place but systemd was not reloaded and nothing was enabled or restarted; deploy again" >&2
  exit 1
fi
# Migrate the database to the new release's schema now, still under the compose lock and with
# no bot container (removed above): the API restarted below, and every other reader of the new
# release, reads only its own schema, so the days the previous release wrote would stay
# unreadable until the bot's next start migrated them. migrate-database keeps a verified copy of
# the old schema first (Store.open) and never creates a database; no network, no env file.
if ! "$docker" run --rm --pull never --cap-drop ALL --security-opt no-new-privileges \
    --network none --entrypoint python \
    --mount "type=bind,source=$config,target=/app/config/bot.toml,readonly" \
    --mount "type=bind,source=$data,target=/app/data" \
    "$image" -m tickr.runtime --config /app/config/bot.toml migrate-database; then
  echo "refused: database-not-migrated: the database could not be brought to the new release's schema (read the migrate-database line above); the new units, ports.env and limits.env are in place but systemd was not reloaded and nothing was enabled or restarted; deploy again" >&2
  exit 1
fi
# A running watchdog keeps the image and environment it was created from until its next timer
# run, so the alerts and the Live Activity publisher would run the previous release: recreate it
# now from the new limits.env (`up -d` recreates it because every release has its own image tag;
# a changed secret alone, in the env file the entrypoint reads, does not; the bot is not running,
# refused above), still under the compose lock. A stopped one is left
# alone: its timer creates it from the new release.
if ! watchdog=$(bot_compose "$etc/limits.env" ps --status running -q watchdog); then
  echo "refused: watchdog-state-unknown: cannot read whether the watchdog container runs (read the docker line above); the new units, ports.env and limits.env are in place and the database is migrated, but systemd was not reloaded and nothing was enabled or restarted; deploy again" >&2
  exit 1
fi
if [ -n "$watchdog" ] && ! bot_compose "$etc/limits.env" up -d watchdog; then
  echo "refused: watchdog-not-recreated: the running watchdog could not be recreated from the new release (read the docker line above); the new units, ports.env and limits.env are in place and the database is migrated, but systemd was not reloaded and nothing was enabled or restarted; deploy again" >&2
  exit 1
fi
# The recreated watchdog must carry Docker's restart policy unless-stopped (compose.yaml), so a
# crash or an out-of-memory kill restarts it at once instead of leaving no safety check.
if [ -n "$watchdog" ]; then
  if ! watchdog=$(bot_compose "$etc/limits.env" ps --status running -q watchdog) \
      || { [ -n "$watchdog" ] \
           && ! policy=$("$docker" inspect -f '{{.HostConfig.RestartPolicy.Name}}' "$watchdog"); }; then
    echo "refused: watchdog-state-unknown: the recreated watchdog container cannot be read (read the docker line above); the new units, ports.env and limits.env are in place and the database is migrated, but systemd was not reloaded and nothing was enabled or restarted; deploy again" >&2
    exit 1
  fi
  if [ -z "$watchdog" ]; then
    echo "refused: watchdog-not-running: the recreated watchdog is not running (ended or restarting: read docker logs tickr-watchdog-1); the new units, ports.env and limits.env are in place and the database is migrated, but systemd was not reloaded and nothing was enabled or restarted" >&2
    exit 1
  fi
  if [ "$policy" != unless-stopped ]; then
    echo "refused: watchdog-restart-policy: the recreated watchdog's restart policy is '$policy', not unless-stopped (compose.yaml); the new units, ports.env and limits.env are in place and the database is migrated, but systemd was not reloaded and nothing was enabled or restarted" >&2
    exit 1
  fi
fi
exec 9<&-  # release the compose lock
# Hold the timed jobs. systemd counts a timer's next start from its last one, also with
# Persistent=false: when this release moves a start time to a later one that has already passed
# since then, the timer runs its job right at the reload. While this file is there the timed
# units skip their start (ConditionPathExists); systemd still counts that start as the last one,
# so the next is the coming one. The file is removed once the timers run, also when a step fails;
# a reboot clears /run. A start that is really due in these seconds is skipped as well, so the
# skipped units are named below.
timed="tickr-preflight.service tickr-bot.service tickr-watchdog.service tickr-nightly-fetch.service"
condition() { # UNIT PROPERTY: systemd's value, or "unknown" when it cannot be read
  value=$("$systemctl" show -p "$2" --value "$1" 2>/dev/null) || value=""
  echo "${value:-unknown}"
}
before=""  # when systemd last checked each unit's start conditions (0: never)
for unit in $timed; do before="$before $unit=$(condition "$unit" ConditionTimestampMonotonic)"; done
trap 'rm -rf "$scratch"; rm -f "$hold"' EXIT
trap 'exit 1' HUP INT TERM
: > "$hold"
"$systemctl" daemon-reload
"$systemctl" enable tickr-preflight.timer tickr-bot.timer tickr-watchdog.timer tickr-nightly-fetch.timer \
  tickr-bot-restart.path tickr-bot-start.path tickr-api.service tickr-chart-feed.service \
  tickr-backtest-ai.service \
  tickr-watchdog.service
"$systemctl" start tickr-preflight.timer tickr-bot.timer tickr-watchdog.timer tickr-nightly-fetch.timer \
  tickr-bot-restart.path tickr-bot-start.path
rm -f "$hold"
for unit in $timed; do
  after=$(condition "$unit" ConditionTimestampMonotonic)
  met=$(condition "$unit" ConditionResult)
  case "$before $after $met " in *"$unit=unknown "* | *" unknown "*)
    echo "warning: start-skip-unknown: systemd did not say whether a start of $unit was skipped while the deploy reloaded its timer; if its configured time is right now, treat it as missed (docs/deploy-server.md, step 9)" >&2
    continue ;;
  esac
  case "$before " in *" $unit=$after "*) continue ;; esac  # not started meanwhile
  if [ "$met" = no ]; then
    echo "warning: start-skipped: the timer of $unit came due while the deploy reloaded it, and that start was skipped; if its configured time is right now, treat it as missed (docs/deploy-server.md, step 9)" >&2
  fi
done
"$systemctl" restart tickr-api.service tickr-chart-feed.service tickr-backtest-ai.service
# (7) The watchdog's start at boot: Docker's own restart at boot can come before the env file
# exists and is then refused (compose.yaml, "Missing host files"); this unit starts it after
# tickr-secrets.service. Enabled above; refuse unless systemd says so.
if [ "$("$systemctl" is-enabled tickr-watchdog.service 2>/dev/null || true)" != enabled ]; then
  echo "refused: watchdog-not-enabled: tickr-watchdog.service is not enabled after the deploy, so no watchdog would start after a reboot (the release is installed and running; run: systemctl enable tickr-watchdog.service)" >&2
  exit 1
fi
echo "deployed: release image of $commit; units installed in $units_dir, ports.env and limits.env in $etc"
