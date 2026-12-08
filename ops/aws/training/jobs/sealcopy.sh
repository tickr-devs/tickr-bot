#!/bin/bash
# Copy-only job of the auto-restart group tickr-download: Massive flat files of sealed days, byte for
# byte, into sealed/<set>/<day>.csv.gz. Uploaded as scripts/tickboot.sh for its run (the conversion
# job stays in the bucket under its md5 name). No file is opened, parsed, converted or summarised:
# each one is streamed from Massive into the bucket and checked by its size only.
# Days FIRST..LAST are sealed: they may be stored, never read, so nothing here looks inside a file.
# Contract with the wrapper (user-data.sh): resumes from S3 (a file whose stored size equals
# Massive's is skipped); on SIGTERM or STOP_FILE stops within 90 s; exit 0 only when every listed
# file is stored. Env from the wrapper: BUCKET, JOB, STOP_FILE, AWS_DEFAULT_REGION.
# Writes only under sealed/ and jobs/download/ (log and receipt: keys, sizes and counts).
# The Massive keys are read from the secret by the machine role into two shell variables, given
# only to the download side of each copy, and never printed or written.
set -u -o pipefail
export HOME=/root PATH=/usr/local/bin:/usr/bin:/bin:$PATH
FIRST=2026-11-20                     # first day copied (inclusive)
LAST=2026-12-07                      # last day copied (inclusive)
SETS="minute_aggs_v1 day_aggs_v1 second_aggs_v1 trades_v1 quotes_v1"   # small sets first
PARALLEL=3                           # files copied at once
MASSIVE_CONC=2                       # ranged requests per file on the Massive side (its per-key connection limit)
TRIES=4                              # attempts per file inside one run, 30 s x attempt apart, before the file counts as failed
SECRET=tickr-research/massive-flatfiles
MEP=https://files.massive.com        # Massive flat-file endpoint
MBK=flatfiles                        # Massive flat-file bucket
J=s3://$BUCKET/jobs/$JOB
TAG=sealcopy-${FIRST}_${LAST}
W=/work/sealcopy; mkdir -p $W; : > $W/fail
IID=$(T=$(curl -s -m 2 -X PUT http://169.254.169.254/latest/api/token -H 'X-aws-ec2-metadata-token-ttl-seconds: 60'); curl -s -m 2 -H "X-aws-ec2-metadata-token: $T" http://169.254.169.254/latest/meta-data/instance-id | tr -dc a-z0-9-); IID=${IID:-unknown-$$}
LOG=$W/$TAG-$IID.log
say() { echo "$(date -u +%FT%TZ) $*" >> $LOG; aws s3 cp $LOG $J/logs/$TAG-$IID.log --only-show-errors || true; }
# On SIGTERM: mark the stop and end every running copy at once (the wrapper's 90 s; a quotes file
# takes minutes). The copies' unfinished multipart uploads are aborted at the next start.
trap 'touch "$STOP_FILE"; pkill -TERM -P $$ 2>/dev/null; pkill -TERM -f "s3 cp" 2>/dev/null' TERM

# 128 MB parts: a 20 GB file is about 160 parts (Deep Archive bills every part request).
aws configure set default.s3.multipart_chunksize 128MB
aws configure set default.s3.max_concurrent_requests 8

{ read -r MK; read -r MS; } < <(aws secretsmanager get-secret-value --secret-id $SECRET --query SecretString --output text \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["MASSIVE_S3_ACCESS_KEY_ID"]); print(d["MASSIVE_S3_SECRET_ACCESS_KEY"])')
[ -n "${MK:-}" ] && [ -n "${MS:-}" ] || { say "REFUSED: secret $SECRET could not be read"; exit 1; }
# The Massive side has its own CLI settings: fewer parallel ranged reads and the CLI's adaptive retries
# for throttling answers. Keys go only into this side's environment.
printf '[default]\nregion = %s\ns3 =\n  max_concurrent_requests = %s\n  multipart_chunksize = 64MB\n' "$AWS_DEFAULT_REGION" $MASSIVE_CONC > $W/massive.cfg
massive() { AWS_CONFIG_FILE=$W/massive.cfg AWS_RETRY_MODE=adaptive AWS_MAX_ATTEMPTS=10 AWS_ACCESS_KEY_ID="$MK" AWS_SECRET_ACCESS_KEY="$MS" aws --endpoint-url $MEP "$@"; }

# Months touched by FIRST..LAST, as YYYY/MM.
months() { d=${FIRST:0:7}-01; while [[ "$d" < "${LAST:0:7}-02" ]]; do date -u -d "$d" +%Y/%m; d=$(date -u -d "$d +1 month" +%F); done; }
dest() { case $1 in trades_v1|quotes_v1) echo DEEP_ARCHIVE ;; *) echo STANDARD ;; esac; }

# Unfinished multipart uploads under sealed/ (a copy stopped or failed mid-file) are billed until
# aborted: abort them before anything else, so nothing is left from an earlier run.
aws s3api list-multipart-uploads --bucket $BUCKET --prefix sealed/ --query 'Uploads[].[Key,UploadId]' --output text \
  | while read -r k id; do
      [ "$k" = None ] || [ -z "$k" ] && continue
      aws s3api abort-multipart-upload --bucket $BUCKET --key "$k" --upload-id "$id" && say "aborted unfinished upload of $k"
    done

# The list: every Massive key of SETS dated FIRST..LAST, with its size. A failed listing refuses;
# an empty one is a fact and goes into the receipt.
: > $W/list
for ds in $SETS; do
  n=0
  for ym in $(months); do
    out=$(massive s3api list-objects-v2 --bucket $MBK --prefix "us_stocks_sip/$ds/$ym/" --query 'Contents[].[Key,Size]' --output text) \
      || { say "REFUSED: listing us_stocks_sip/$ds/$ym/ failed"; exit 1; }
    while read -r k s; do
      [ "$k" = None ] || [ -z "$k" ] && continue
      day=$(basename "$k" .csv.gz)
      [[ "$day" < "$FIRST" || "$day" > "$LAST" ]] && continue
      echo "$ds $k $s sealed/${ds%_v1}/$day.csv.gz" >> $W/list; n=$((n + 1))
    done <<< "$out"
  done
  say "listed $ds: $n files"
done
say "list: $(wc -l < $W/list) files, $(awk '{s+=$3} END{printf "%.2f", s/1e9}' $W/list) GB"

# Stored size of a key: prints it, or "absent" on a 404; any other answer fails.
stored() {
  out=$(aws s3api head-object --bucket $BUCKET --key "$1" --query ContentLength --output text 2>&1); rc=$?
  [ $rc -eq 0 ] && { echo "$out"; return 0; }
  case "$out" in *"Not Found"*|*"(404)"*) echo absent; return 0 ;; esac
  return 1
}
# One error line of a failed side for the log: the CLI's message only (no keys are in it), at most 300 bytes.
errline() { tr '\n' ' ' < "$1" | head -c 300; }
copy_one() {
  ds=$1 k=$2 s=$3 key=$4 e=$W/err.$(echo "$key" | tr / _)
  for a in $(seq $TRIES); do
    [ -e "$STOP_FILE" ] && return 0
    have=$(stored "$key") || { echo "$key head-failed" >> $W/fail; return 0; }
    if [ "$have" = "$s" ]; then
      [ "$a" -eq 1 ] && echo -e "$key\t$s\tskipped" >> $W/receipt || echo -e "$key\t$s\tcopied" >> $W/receipt
      return 0
    fi
    massive s3 cp "s3://$MBK/$k" - --only-show-errors 2> $e.get \
      | aws s3 cp - "s3://$BUCKET/$key" --storage-class "$(dest $ds)" --expected-size "$s" --only-show-errors 2> $e.put
    rc=("${PIPESTATUS[@]}")
    have=$(stored "$key") || { echo "$key head-failed" >> $W/fail; return 0; }
    if [ "$have" = "$s" ]; then echo -e "$key\t$s\tcopied" >> $W/receipt; rm -f $e.get $e.put; return 0; fi
    [ -e "$STOP_FILE" ] && return 0
    say "attempt $a of $TRIES failed for $key (get exit ${rc[0]}, put exit ${rc[1]}, stored $have of $s): get: $(errline $e.get) | put: $(errline $e.put)"
    [ "$a" -lt "$TRIES" ] && sleep $((30 * a))
  done
  rm -f $e.get $e.put
  echo "$key copy-failed" >> $W/fail
}
: > $W/receipt
running=0
while read -r ds k s key; do
  [ -e "$STOP_FILE" ] && break
  copy_one "$ds" "$k" "$s" "$key" &
  running=$((running + 1))
  if [ $running -ge $PARALLEL ]; then wait -n; running=$((running - 1)); fi
done < $W/list
wait
[ -e "$STOP_FILE" ] && pkill -TERM -P $$ 2>/dev/null
unset MK MS

{ echo -e "key\tbytes\taction"; sort $W/receipt; } | aws s3 cp - $J/receipt-$TAG.tsv --only-show-errors || true
c=$(grep -c copied $W/receipt); sk=$(grep -c skipped $W/receipt); f=$(wc -l < $W/fail)
say "copied $c, skipped $sk, failed $f, of $(wc -l < $W/list)"
[ -s $W/fail ] && { say "FAILED: $(head -c 2000 $W/fail | tr '\n' ';')"; exit 1; }
[ -e "$STOP_FILE" ] && { say "stopped before the end"; exit 1; }
[ $((c + sk)) -eq "$(wc -l < $W/list)" ] || { say "REFUSED: stored count does not match the list"; exit 1; }
say "DONE"
