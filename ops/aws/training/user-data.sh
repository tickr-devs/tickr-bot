#!/bin/bash
# First boot of a training machine. Hard stop: the machine powers off (and so terminates,
# launch template) ${max_runtime_minutes} minutes after boot, whatever is running. A machine of
# an auto-restart group is then replaced and its job resumes from S3.
set -eu
shutdown -h +${max_runtime_minutes}
%{ if job != "" ~}
# Any setup error: try to stop the group (once the CLI exists) and power off now, not in 24 h.
fail_boot() {
  aws autoscaling set-desired-capacity --region ${region} --auto-scaling-group-name ${group} --desired-capacity 0 || true
  shutdown -h now
}
trap fail_boot ERR
%{ endif ~}
apt-get update -q
apt-get install -y -q python3-venv git unzip curl
# Installers run as root, so each is a pinned version checked against its pinned sha256
# (variable "installers"); a mismatch stops the setup here, before anything runs.
curl -sSfL https://awscli.amazonaws.com/awscli-exe-linux-x86_64-${aws_cli_version}.zip -o /tmp/awscli.zip
echo "${aws_cli_sha256}  /tmp/awscli.zip" | sha256sum -c -
unzip -q /tmp/awscli.zip -d /tmp
/tmp/aws/install
# uv: its official wheel from PyPI; only the uv binary inside it is used.
curl -sSfL "${uv_wheel_url}" -o /tmp/uv.whl
echo "${uv_sha256}  /tmp/uv.whl" | sha256sum -c -
unzip -q -j -o /tmp/uv.whl "uv-${uv_version}.data/scripts/uv" -d /usr/local/bin
chmod 755 /usr/local/bin/uv
install -d -o ubuntu -g ubuntu /work
echo "bucket=${bucket}" > /work/README
%{ if job != "" ~}

# --- Auto-restart job "${job}" (group ${group}) -----------------------------------------------
# Contract for the job script (s3://${bucket}/${job_script}, owned by research):
# - resume from what it already saved in S3; save progress to S3 as often as it can;
# - on SIGTERM, or when /work/STOP appears, save and exit within 90 seconds;
# - exit 0 only when the whole job is finished.
# Env: BUCKET, JOB, STOP_FILE, AWS_DEFAULT_REGION. jobs/${job}/failures counts failed runs
# (a job script that cannot be fetched counts too).
# The wrapper runs it only while s3://${bucket}/jobs/${job}/until holds a future Unix time
# (written after the owner's yes on a named sum) and no jobs/${job}/done exists (for a pilot
# machine of a run under Models/Entry/ or Models/Exit/: that run's <run>/ctl/until and done).
# Why the wrapper stopped a machine's job is in jobs/${job}/stop-<instance id>.txt (for a run under
# Models/: <run>/ctl/stop-<instance id>.txt), written
# before the job gets its SIGTERM: "<unix time> <reason> <detail>", reason one of spot-notice,
# until-passed, done-marker, until-unreadable, job-finished, job-finished-unrecorded,
# job-stopped (the job wrote /work/STOP itself), failure-limit, boot-mismatch (a dispatch's own
# script is missing, unreadable, or differs from its digest tag, or the machine's tickr:run tag
# is unreadable or of an unknown shape), job-failed (a pilot machine's job exited non-zero).
cat > /usr/local/bin/tickr-job <<'WRAP'
#!/bin/bash
set -u
export AWS_DEFAULT_REGION=${region} BUCKET=${bucket} JOB=${job} STOP_FILE=/work/STOP
# K: the key prefix of this machine's controls (until, done, failures, stop records). A group
# machine and a pilot machine of an l1/search run use the group's jobs/${job}; a pilot machine
# whose tickr:run names a run under Models/Entry/ or Models/Exit/ uses that run's own
# <run>/ctl, so two runs side by side never read or end each other's deadline or done marker
# (set below, before admission).
K=jobs/${job}
M=s3://${bucket}/$K
# Every metadata call is bounded (2 s), so no read can hold up the Spot watch below.
imds() {
  t=$(curl -s --connect-timeout 1 --max-time 2 -X PUT http://169.254.169.254/latest/api/token -H 'X-aws-ec2-metadata-token-ttl-seconds: 60')
  curl -sf --connect-timeout 1 --max-time 2 -H "X-aws-ec2-metadata-token: $t" "http://169.254.169.254/latest/meta-data/$1"
}
# The real instance id, or no job at all: every record this machine writes is named by it, and a
# made-up id would hide them from the launcher that waits for this exact one.
iid=""
for _ in 1 2 3 4 5 6 7 8 9 10; do
  v=$(imds instance-id) && case "$v" in i-[0-9a-f]*) iid=$v; break ;; esac
  sleep 3
done
if [ -z "$iid" ]; then echo "stop: no instance id from the metadata service"; shutdown -h now; exit 1; fi
# Why this machine's job stops, kept in S3 (a stopped machine leaves nothing else to read).
# The write is cut off after 15 s: on a spot notice it runs inside the 2-minute warning, before
# the job's 90 s to save (5 s poll + 15 s + 90 s stays under 120 s).
record_stop() {
  echo "$(date -u +%s) $1 $2" | timeout 15 aws s3 cp - "$M/stop-$iid.txt" || true
  echo "stop: $1 $2"
}
# A pilot machine (dispatch_boot "required") is never a member of the group: it ends only itself
# and never sets the group's capacity, which belongs to the group's own work.
stop_group() {
  [ "${dispatch_boot}" = required ] ||
    aws autoscaling set-desired-capacity --auto-scaling-group-name ${group} --desired-capacity 0 || true
  shutdown -h now
}
# Reads retry a few times, so one S3 hiccup does not end the job. Each attempt is captured on its
# own and bounded (20 s): only the whole output of one successful attempt is the answer, never the
# partial output of a failed one joined to the next. A done marker that cannot be checked counts
# as unknown (keep going).
s3_read() {
  for _ in 1 2 3 4 5; do
    if out=$(timeout 20 aws s3 cp "$1" - 2>/dev/null); then printf '%s\n' "$out"; return 0; fi
    sleep 3
  done
  return 1
}
# 0: the object exists; 1: S3 answered that it does not (404); 2: unknown. A 404 needs both the
# CLI's service-error exit code (254) and the Not Found text, since "absent" can stop the group.
exists() {
  for _ in 1 2 3; do
    out=$(timeout 20 aws s3api head-object --bucket ${bucket} --key "$K/$1" 2>&1); rc=$?
    [ "$rc" -eq 0 ] && return 0
    if [ "$rc" -eq 254 ]; then case "$out" in *"Not Found"*|*"(404)"*) return 1 ;; esac; fi
    sleep 3
  done
  return 2
}
is_done() { exists done; }
# 0: allowed; 1: the deadline was read and has passed, is not one whole decimal number of 1 to
# 10 digits, or S3 says it is gone (each is a definite answer and stops at once); 2: unknown (the
# deadline could not be read: S3, credentials or the metadata service failing); 3: the done
# marker is set.
allowed() {
  u=""
  if ! raw=$(s3_read "$M/until"); then
    exists until; [ $? -eq 1 ] && { u=gone; return 1; }
    return 2
  fi
  case "$raw" in
    "" | *[!0-9]* | ???????????*) u=garbled; return 1 ;;
  esac
  u=$raw
  [ "$(date +%s)" -lt "$u" ] || return 1
  if is_done; then return 3; fi
  return 0
}
# A check whose deadline cannot be read is not a stop by itself: only ${max_unreadable} unknown
# checks in a row are (a passing failure of S3 or of the credentials must not end a paid run;
# a deadline that stays unreadable must). Sets `reason` and `detail` when the job has to stop.
unreadable=0
reason=""
detail=""
must_stop() {
  allowed
  case $? in
    0) unreadable=0; return 1 ;;
    1) reason=until-passed; detail="deadline $u"; return 0 ;;
    3) reason=done-marker; detail="$K/done is set"; return 0 ;;
  esac
  unreadable=$((unreadable + 1))
  echo "deadline unreadable ($unreadable of ${max_unreadable} checks in a row)"
  [ "$unreadable" -ge ${max_unreadable} ] || return 1
  reason=until-unreadable
  detail="on ${max_unreadable} checks in a row"
  return 0
}
# SIGTERM to the whole job, 90 s to save (the contract), then SIGKILL.
stop_job() {
  touch /work/STOP
  kill -TERM -- "-$pid" 2>/dev/null
  for _ in $(seq 18); do kill -0 "$pid" 2>/dev/null || return 0; sleep 5; done
  kill -KILL -- "-$pid" 2>/dev/null
}
spot_notice() {
  notice=$(imds spot/instance-action)
}
# A pilot machine's controls: its tickr:run tag, read before any admission. A run under
# Models/{Entry,Exit}/<8 hex>/run/<tag> keeps its until, done and stop records under <run>/ctl; a
# run under l1/search/<8 hex>/run/<tag> (the launcher of that layout) keeps the group's controls.
# The whole tag must have one of these two shapes. A tag of any other shape, or one that cannot be
# read after its retries, ends the machine: it never falls back to the group's controls, which may
# belong to another run.
if [ "${dispatch_boot}" = required ]; then
  run=""
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    run=$(imds tags/instance/tickr:run) && break
    run=""
    sleep 3
  done
  [ -n "$run" ] || { record_stop boot-mismatch "no tickr:run tag from the metadata service"; shutdown -h now; exit 0; }
  if [[ "$run" =~ ^Models/(Entry|Exit)/[0-9a-f]{8}/run/[a-z0-9][a-z0-9-]*$ ]]; then
    K=$run/ctl
    M=s3://${bucket}/$K
  elif ! [[ "$run" =~ ^l1/search/[0-9a-f]{8}/run/[a-z0-9][a-z0-9-]*$ ]]; then
    record_stop boot-mismatch "the tickr:run tag is neither Models/{Entry,Exit}/<8 hex>/run/<tag> nor l1/search/<8 hex>/run/<tag>"
    shutdown -h now
    exit 0
  fi
fi
# Before the job starts: an unknown deadline is waited out the same way, one check a minute.
while :; do
  if must_stop; then record_stop "$reason" "$detail (before the job started)"; stop_group; exit 0; fi
  [ "$unreadable" -eq 0 ] && break
  sleep 60
done
# Crash loop guard (group machines): every failed run counts in the shared counter, a job script that cannot be
# fetched as well as one that exits non-zero, so a permanent error cannot relaunch machines
# forever; after max_failures failed runs the group stops until research looks.
fail_run() {
  if [ "${dispatch_boot}" = required ]; then
    # a pilot machine's failure is its own dispatch's: recorded, never in the shared counter
    record_stop job-failed "$1"; sleep 60; shutdown -h now; return 0
  fi
  f=$(( $(s3_read "$M/failures" | tr -dc 0-9 || true) + 1 ))
  echo "$f" | timeout 20 aws s3 cp - "$M/failures" || true
  echo "$1 (failure $f of ${max_failures})"
  if [ "$f" -ge ${max_failures} ]; then
    record_stop failure-limit "$1 (failure $f of ${max_failures})"; stop_group
  fi
  sleep 60; shutdown -h now
}
# The script this machine runs. A pilot machine (dispatch_boot "required", set only by the pilot
# launch template, whose instance tags are readable from the metadata service) fetches its
# dispatch's own copy: the job script's name with -<tickr:dispatch> before .sh, written create-only
# by the launcher, and runs it only when its MD5 is the tickr:boot-md5 the dispatch named, so a
# script another start wrote meanwhile is never run. A tag that cannot be read is retried, then the
# machine stops: it never falls back to the shared script. Other machines run the shared job script.
# A pilot machine that cannot run its own script ends only itself (own_end): it never sets the
# group's capacity and never counts in the shared failure counter, which belong to other work.
own_end() { record_stop boot-mismatch "$1"; shutdown -h now; exit 0; }
src="${job_script}"
if [ "${dispatch_boot}" = required ]; then
  tok=""; want=""
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    tok=$(imds tags/instance/tickr:dispatch) && want=$(imds tags/instance/tickr:boot-md5) && break
    tok=""; want=""
    sleep 3
  done
  [ -n "$tok" ] || own_end "no tickr:dispatch and tickr:boot-md5 tags from the metadata service"
  case "$tok" in
    -* | *[!A-Za-z0-9-]*) own_end "the dispatch tag is not a token" ;;
  esac
  case "$want" in
    *[!0-9a-f]*) own_end "dispatch $tok: boot digest not lowercase hex" ;;
    ????????????????????????????????) ;;
    *) own_end "dispatch $tok: boot digest is not 32 characters" ;;
  esac
  src=$(printf '%s' "${job_script}" | sed "s/[.]sh$/-$tok.sh/")
  got=""
  for _ in 1 2 3; do
    timeout 120 aws s3 cp "s3://${bucket}/$src" /work/job.sh && { got=$(md5sum /work/job.sh | cut -c1-32); break; }
    sleep 5
  done
  [ -n "$got" ] || own_end "dispatch $tok: $src could not be fetched"
  [ "$got" = "$want" ] || own_end "dispatch $tok: $src has md5 $got, the dispatch named $want"
else
  timeout 120 aws s3 cp "s3://${bucket}/$src" /work/job.sh || { fail_run "job script could not be fetched"; exit 1; }
fi
# Admission again right before the job starts: the deadline may have passed, the done marker
# appeared or a Spot notice arrived while the script was fetched. The Spot notice is read last,
# right before the job's first line.
while :; do
  if must_stop; then record_stop "$reason" "$detail (before the job started)"; stop_group; exit 0; fi
  [ "$unreadable" -eq 0 ] && break
  sleep 60
done
if spot_notice; then
  record_stop spot-notice "$notice (before the job started)"; shutdown -h now; exit 0
fi
cd /work
rm -f /work/STOP /work/SPOT
setsid bash /work/job.sh &
pid=$!
# The Spot watch runs on its own, every 5 s, with only bounded metadata calls: a slow S3 check
# in the loop below can never delay it past the 2-minute warning. It marks its own stop with
# /work/SPOT: /work/STOP is also written by the job itself (a lost lease, its money cutoff), and
# that must never switch off the deadline checks below.
( while kill -0 "$pid" 2>/dev/null; do
    sleep 5
    if spot_notice; then touch /work/SPOT; record_stop spot-notice "$notice"; stop_job; exit 0; fi
  done ) &
watch=$!
while kill -0 "$pid" 2>/dev/null; do
  sleep 60
  kill -0 "$pid" 2>/dev/null || break
  [ -e /work/SPOT ] && continue  # the Spot watch is stopping the job
  if must_stop; then
    record_stop "$reason" "$detail"
    stop_job; stop_group; exit 0
  fi
done
wait "$pid"; rc=$?
wait "$watch" 2>/dev/null
if [ -e /work/SPOT ]; then
  echo "job stopped for a spot notice"
  shutdown -h now
elif [ -e /work/STOP ]; then
  # the job stopped itself (/work/STOP: a lost lease, its money cutoff): recorded, and this
  # machine ends; whether the job is finished is the job's own records' word, never assumed
  record_stop job-stopped "exit $rc, the job wrote /work/STOP"
  shutdown -h now
elif [ "$rc" -eq 0 ]; then
  # Finished. The done marker is written and read back; when it cannot be made durable the stop
  # record says so, and a later run finds the finished result in S3 and does not train again.
  rec=no
  for _ in 1 2 3 4 5; do
    date -u +%s | timeout 20 aws s3 cp - "$M/done" && exists done && { rec=yes; break; }
    sleep 3
  done
  if [ "$rec" = yes ]; then record_stop job-finished "exit 0"
  else record_stop job-finished-unrecorded "exit 0, $K/done could not be written"; fi
  stop_group
else
  fail_run "job exited $rc"
fi
WRAP
chmod 755 /usr/local/bin/tickr-job
nohup /usr/local/bin/tickr-job >> /var/log/tickr-job.log 2>&1 &
%{ endif ~}
