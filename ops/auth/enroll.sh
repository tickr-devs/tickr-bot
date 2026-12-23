#!/bin/bash
# The bot API's one enrollment with tickr-auth, run from the operator's Mac (docs/auth.md,
# "Enrollment"). Needs the AWS CLI with the Session Manager plugin, an AWS SSO session
# (AWS_PROFILE), and a Python with this repository's requirements (TICKR_PY, default
# .venv/bin/python here).
#
#   ops/auth/enroll.sh install   once, before the config pull request: makes the operator key
#                                and the deployment id, writes the create-only "installed" record
#                                and prints the two [sync] values and the [api] value to commit
#   ops/auth/enroll.sh enroll    after the deploy that enables enrollment: challenge, reservation
#                                record, signed grant over an unlogged session, both sides read
#                                back and compared, then the create-only "consumed" record
#   ops/auth/enroll.sh status    read only: the records and both sides' status
#
# Records live in the Object Lock bucket tickr-auth-enrollment-<account> (tickr-infra
# ops/aws/bot/enrollment.tf), each written once with If-None-Match. Anything other than a clean
# read or a confirmed absence stops the script; an ambiguous step is never repeated: it leaves
# the enrollment to recovery (docs/auth.md, "Recovery").
#
# Nothing secret is printed: the operator key stays in its 0600 file, the grant travels only on
# the session's standard input, and both sides report the claim as a SHA-256.
set -euo pipefail

INSTANCE_NAME=tickr-bot            # the bot server's Name tag (tickr-infra ops/aws/bot)
API_CONTAINER=tickr-api-1
AUTH_CONTAINER=tickr-auth-auth-1
API_CONFIG=/app/config/bot.toml
AUTH_CONFIG=/app/config/auth.toml
KEY_FILE=${TICKR_ENROLL_KEY:-$HOME/.config/tickr/enroll-operator.key}
MAX_CLOCK_SKEW_SECONDS=5           # Mac clock vs the server's expiry: refused beyond this
HERE=$(cd "$(dirname "$0")/../.." && pwd)
PY=${TICKR_PY:-$HERE/.venv/bin/python}
WORK=$(mktemp -d); trap 'rm -rf "$WORK"' EXIT; chmod 700 "$WORK"

stop() { echo "STOP: $*" >&2; exit 1; }
[ -n "${AWS_PROFILE:-}" ] || stop "set AWS_PROFILE (the SSO profile) first"
export AWS_REGION=${AWS_REGION:-us-east-1}
command -v session-manager-plugin >/dev/null || stop "the Session Manager plugin is not installed"
"$PY" -c 'import cryptography' 2>/dev/null || stop "TICKR_PY cannot import cryptography"

account=$(aws sts get-caller-identity --query Account --output text) || stop "no AWS session"
bucket="tickr-auth-enrollment-$account"
json() { "$PY" -c 'import json,sys; d=json.load(sys.stdin); print(d.get(sys.argv[1], ""))' "$1"; }

# read_record <name>: the record's JSON on stdout, exit 3 when it surely does not exist, stop
# on every other outcome (an unreadable or hidden record is never taken as absent).
read_record() {
  local key="api/$1.json" err="$WORK/err"
  local versions
  versions=$(aws s3api list-object-versions --bucket "$bucket" --prefix "$key" \
    --query '[length(Versions || `[]`), length(DeleteMarkers || `[]`)]' --output text) \
    || stop "cannot list $key"
  case "$versions" in
    "0	0") return 3 ;;
    "1	0") ;;
    *) stop "$key has versions/delete markers '$versions': recovery only" ;;
  esac
  aws s3api get-object --bucket "$bucket" --key "$key" "$WORK/$1.json" >/dev/null 2>"$err" \
    || stop "cannot read $key: $(head -c 200 "$err")"
  cat "$WORK/$1.json"
}

# create_record <name> <json>: written once; any failure stops (the outcome is then unknown).
create_record() {
  printf '%s' "$2" > "$WORK/new.json"
  aws s3api put-object --bucket "$bucket" --key "api/$1.json" --if-none-match '*' \
    --body "$WORK/new.json" --content-type application/json >/dev/null \
    || stop "creating api/$1.json failed or its answer was lost: recovery only (do not rerun)"
  echo "record api/$1.json created"
}

instance() {
  aws ec2 describe-instances --filters "Name=tag:Name,Values=$INSTANCE_NAME" \
    "Name=instance-state-name,Values=running" --query 'Reservations[].Instances[].InstanceId' \
    --output text
}

# Session Manager must keep no transcript: no S3 or CloudWatch logging in the account's
# preferences document (absent = defaults, which log nothing).
check_no_session_logs() {
  local doc
  if ! doc=$(aws ssm get-document --name SSM-SessionManagerRunShell --query Content \
      --output text 2>"$WORK/err"); then
    grep -q InvalidDocument "$WORK/err" && return 0
    stop "cannot read the Session Manager preferences: $(head -c 200 "$WORK/err")"
  fi
  printf '%s' "$doc" | "$PY" -c '
import json, sys
inputs = json.load(sys.stdin).get("inputs", {})
on = [k for k in ("s3BucketName", "cloudWatchLogGroupName") if inputs.get(k)]
sys.exit("session logging is on: " + ", ".join(on) if on else 0)' \
    || stop "Session Manager would record the session; turn its logging off first"
}

# on_server <command>: a read-only command through Run Command (its output holds digests only).
on_server() {
  local iid=$1 cmd=$2 id status
  "$PY" -c 'import json,sys; json.dump({"commands": [sys.argv[1]]}, open(sys.argv[2], "w"))' \
    "$cmd" "$WORK/params.json"
  id=$(aws ssm send-command --instance-ids "$iid" --document-name AWS-RunShellScript \
    --parameters "file://$WORK/params.json" --query Command.CommandId --output text)
  status=Pending
  while [ "$status" = Pending ] || [ "$status" = InProgress ] || [ "$status" = Delayed ]; do
    sleep 2
    status=$(aws ssm get-command-invocation --command-id "$id" --instance-id "$iid" \
      --query Status --output text 2>/dev/null || echo Pending)
  done
  [ "$status" = Success ] || stop "server command failed ($status): $cmd"
  aws ssm get-command-invocation --command-id "$id" --instance-id "$iid" \
    --query StandardOutputContent --output text
}

auth_status() { on_server "$1" "docker exec $AUTH_CONTAINER python -m tickr.auth --config $AUTH_CONFIG enrollment-status"; }
api_status() { on_server "$1" "docker exec $API_CONTAINER python -m tickr.api --config $API_CONFIG auth-sync-status"; }
key_sha() { "$PY" -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$KEY_FILE"; }

cmd=${1:-}
case "$cmd" in
install)
  [ ! -e "$KEY_FILE" ] || stop "$KEY_FILE exists: an operator key was made before"
  if read_record installed >/dev/null; then stop "api/installed.json exists already"; else
    [ $? = 3 ] || exit 1; fi
  mkdir -p "$(dirname "$KEY_FILE")"
  line=$(cd "$HERE" && PYTHONPATH=src "$PY" -m tickr.auth new-operator-key --out "$KEY_FILE")
  public=$(printf '%s' "$line" | sed -n 's/.*enroll_public_key = "\([^"]*\)".*/\1/p')
  [ -n "$public" ] || stop "no public key printed"
  deployment=$("$PY" -c 'import secrets; print(secrets.token_hex(16))')
  create_record installed "$("$PY" -c 'import json,sys,time; print(json.dumps({"v": 1,
    "deployment": sys.argv[1], "recipient": "api", "account": sys.argv[2], "region": sys.argv[3],
    "enroll_key_sha256": sys.argv[4], "created_at": int(time.time())}))' \
    "$deployment" "$account" "$AWS_REGION" "$(key_sha)")"
  echo "config/auth.toml [sync]: deployment = \"$deployment\""
  echo "config/auth.toml [sync]: enroll_public_key = \"$public\""
  echo "config/bot.toml  [api]:  auth_sync_deployment = \"$deployment\""
  ;;
enroll)
  [ -f "$KEY_FILE" ] || stop "no operator key at $KEY_FILE"
  installed=$(read_record installed) || stop "no api/installed.json: run install first"
  deployment=$(printf '%s' "$installed" | json deployment)
  [ "$(printf '%s' "$installed" | json enroll_key_sha256)" = "$(key_sha)" ] \
    || stop "the operator key is not the installed one"
  for name in reserved consumed; do
    if read_record "$name" >/dev/null; then stop "api/$name.json exists: enrollment was tried before; recovery only"; else
      [ $? = 3 ] || exit 1; fi
  done
  check_no_session_logs
  iid=$(instance); [ -n "$iid" ] && [ "${iid#* }" = "$iid" ] || stop "not one running $INSTANCE_NAME"
  before=$(auth_status "$iid")
  [ "$(printf '%s' "$before" | json enrolled)" = False ] || stop "tickr-auth already holds an enrollment"
  [ "$(printf '%s' "$before" | json configured_deployment)" = "$deployment" ] \
    || stop "tickr-auth runs another deployment id"
  [ "$(api_status "$iid" | json checkpoint)" = False ] || stop "the API already has a checkpoint"

  issued=$(on_server "$iid" "docker exec $API_CONTAINER python -m tickr.api --config $API_CONFIG auth-sync-enroll --challenge")
  challenge=$(printf '%s' "$issued" | json challenge)
  expires=$(printf '%s' "$issued" | json expires_at)
  reservation=$("$PY" -c 'import secrets; print(secrets.token_hex(16))')
  create_record reserved "$("$PY" -c 'import hashlib,json,sys,time; print(json.dumps({"v": 1,
    "deployment": sys.argv[1], "reservation": sys.argv[2],
    "challenge_sha256": hashlib.sha256(sys.argv[3].encode()).hexdigest(),
    "expires_at": int(sys.argv[4]), "reserved_at": int(time.time())}))' \
    "$deployment" "$reservation" "$challenge" "$expires")"
  left=$(( expires - $(date +%s) ))
  [ "$left" -gt "$MAX_CLOCK_SKEW_SECONDS" ] || stop "the challenge expires in ${left}s: recovery only"

  grant=$(cd "$HERE" && PYTHONPATH=src "$PY" -m tickr.auth sign-enroll-grant --key "$KEY_FILE" \
    --reservation "$reservation" --challenge "$challenge" --expires-at "$expires") \
    || stop "not signed (is this clone at the deployed commit?): recovery only"
  echo "delivering the grant over a Session Manager session (once)"
  said=$(printf '%s\n' "$grant" | aws ssm start-session --target "$iid" \
    --document-name AWS-StartInteractiveCommand \
    --parameters "command=docker exec -i $API_CONTAINER python -m tickr.api --config $API_CONFIG auth-sync-enroll --grant-stdin" \
    2>&1 | tr -d '\r' | grep -E '^auth-sync-enroll' || true)
  unset grant
  echo "${said:-the API said nothing (answer lost)}"

  after=$(auth_status "$iid"); api=$(api_status "$iid")
  claim=$(printf '%s' "$after" | json claim_sha256)
  # The read-back decides, never the session's answer (which may be lost after the commit).
  ok=$("$PY" - "$after" "$api" "$deployment" "$reservation" <<'PY'
import json, sys
auth, api = json.loads(sys.argv[1]), json.loads(sys.argv[2])
deployment, reservation = sys.argv[3:5]
print("yes" if auth.get("enrolled") and auth["deployment"] == deployment
      and auth["reservation"] == reservation and api.get("checkpoint")
      and api["deployment"] == deployment and api["generation"] == auth["generation"]
      and api["revision"] >= auth["enrolled_revision"] and not api["distrusted"]
      else "no")
PY
)
  [ "$ok" = yes ] || stop "the two sides do not show the same enrollment: recovery only (no consumed record)"
  create_record consumed "$("$PY" -c 'import json,sys,time; a=json.loads(sys.argv[1]); print(json.dumps({"v": 1,
    "deployment": a["deployment"], "reservation": a["reservation"], "grant_sha256": a["grant_sha256"],
    "claim_sha256": a["claim_sha256"], "generation": a["generation"],
    "revision": a["enrolled_revision"], "completed_at": int(time.time())}))' "$after")"
  mv -n "$KEY_FILE" "$KEY_FILE.used"
  echo "enrolled: claim sha256 $claim; the operator key is retired ($KEY_FILE.used)."
  echo "Next: deploy the config with enrollment_enabled = false and enroll_public_key = \"none\"."
  ;;
status)
  for name in installed reserved consumed; do
    if out=$(read_record "$name"); then echo "api/$name.json: $out"; else
      [ $? = 3 ] || exit 1; echo "api/$name.json: none"; fi
  done
  iid=$(instance); [ -n "$iid" ] || stop "no running $INSTANCE_NAME"
  echo "tickr-auth: $(auth_status "$iid")"
  echo "API:        $(api_status "$iid")"
  ;;
*) stop "usage: ops/auth/enroll.sh install|enroll|status" ;;
esac
