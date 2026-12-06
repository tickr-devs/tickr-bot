#!/bin/bash
# READ-ONLY: prints the research bucket's current S3 lifecycle configuration (every rule, as JSON), or says that it has none. Run before setting
# pilot_lifecycle_rules_checked: the Terraform lifecycle resource replaces the bucket's whole configuration, so it may be created only when this prints
# "NO LIFECYCLE CONFIGURATION". Writes nothing and changes nothing. It reads the account id only to form the bucket name, and prints neither.
#   bash s3-lifecycle-read.sh
set -u
export AWS_PROFILE=${AWS_PROFILE:-tickr} AWS_REGION=${AWS_REGION:-us-east-1}
A=$(aws sts get-caller-identity --query Account --output text 2>/dev/null) && [ -n "$A" ] || { echo "NOT READ: the account could not be read (sign in to the profile first)"; exit 2; }
B=tickr-research-$A; E=$(mktemp) || { echo "NOT READ: no temporary file"; exit 2; }; trap 'rm -f "$E"' EXIT
if OUT=$(aws s3api get-bucket-lifecycle-configuration --bucket "$B" --output json 2>"$E"); then
  echo "THE RESEARCH BUCKET HAS A LIFECYCLE CONFIGURATION ($(printf '%s' "$OUT" | python3 -I -c 'import json, sys; print(len(json.load(sys.stdin).get("Rules", [])))') rule(s)); do NOT set pilot_lifecycle_rules_checked until these rules are carried into the Terraform resource:"
  printf '%s\n' "$OUT" | sed "s/$A/<account>/g"
  exit 0
fi
if grep -q NoSuchLifecycleConfiguration "$E"; then echo "NO LIFECYCLE CONFIGURATION on the research bucket: pilot_lifecycle_rules_checked = true creates only the pilot's prefix rules"; exit 0; fi
echo "NOT READ: $(sed "s/$A/<account>/g" "$E" | tail -c 300)"; exit 2
