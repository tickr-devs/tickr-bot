#!/bin/bash
# READ-ONLY: prints the research bucket's current S3 lifecycle configuration (every rule, as JSON), or says that it has none, and whether an
# enabled rule aborts unfinished multipart uploads under every prefix the pilot writes. Writes nothing and changes nothing. No Terraform here
# manages the bucket's lifecycle: a lifecycle resource would replace the whole configuration. It reads the account id only to form the bucket
# name, and prints neither.
#   bash s3-lifecycle-read.sh
set -u
export AWS_PROFILE=${AWS_PROFILE:-tickr} AWS_REGION=${AWS_REGION:-us-east-1}
PREFIXES="l1/search/ scripts/l1/ jobs/train/ Models/Entry/ Models/Exit/ scripts/train2/"   # the prefixes the pilot writes: runs and checkpoints (l1/search/, and Models/Entry/ and Models/Exit/ with each run's controls and logs), its scripts (scripts/l1/, scripts/train2/), the shared control objects and boot logs (jobs/train/)
A=$(aws sts get-caller-identity --query Account --output text 2>/dev/null) && [ -n "$A" ] || { echo "NOT READ: the account could not be read (sign in to the profile first)"; exit 2; }
B=tickr-research-$A; E=$(mktemp) || { echo "NOT READ: no temporary file"; exit 2; }; trap 'rm -f "$E"' EXIT
if OUT=$(aws s3api get-bucket-lifecycle-configuration --bucket "$B" --output json 2>"$E"); then
  echo "THE RESEARCH BUCKET HAS A LIFECYCLE CONFIGURATION ($(printf '%s' "$OUT" | python3 -I -c 'import json, sys; print(len(json.load(sys.stdin).get("Rules", [])))') rule(s)):"
  printf '%s\n' "$OUT" | sed "s/$A/<account>/g"
  printf '%s' "$OUT" | python3 -I -c '
import json, sys
R = json.load(sys.stdin).get("Rules", [])
def prefix(r):   # the key prefix a rule covers: Filter.Prefix, the old top-level Prefix, or Filter.And.Prefix; a tag or size filter narrows it (not counted)
    f = r.get("Filter")
    if f is None: return r.get("Prefix")
    if set(f) <= {"Prefix"}: return f.get("Prefix", "")
    return None
out = []
for p in sys.argv[1].split():
    d = [r["AbortIncompleteMultipartUpload"]["DaysAfterInitiation"] for r in R if r.get("Status") == "Enabled" and "AbortIncompleteMultipartUpload" in r and prefix(r) is not None and p.startswith(prefix(r))]
    out.append("%s %s" % (p, ("aborted after %d day(s)" % min(d)) if d else "NOT COVERED"))
print(("ABORT RULE COVERS EVERY PILOT PREFIX: " if all("NOT" not in o for o in out) else "NO ABORT RULE FOR SOME PILOT PREFIX: ") + "; ".join(out))' "$PREFIXES"
  exit 0
fi
if grep -q NoSuchLifecycleConfiguration "$E"; then echo "NO LIFECYCLE CONFIGURATION on the research bucket: NO ABORT RULE FOR SOME PILOT PREFIX (none of $PREFIXES)"; exit 0; fi
echo "NOT READ: $(sed "s/$A/<account>/g" "$E" | tail -c 300)"; exit 2
