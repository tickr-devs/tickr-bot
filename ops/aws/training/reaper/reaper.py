"""Cloud-side reaper of the training machines a launcher tags with a kill time.

Runs every minute (EventBridge schedule, reaper.tf). It needs no machine, no Mac and no guest:

- an instance tagged tickr:job=<JOB> whose tag tickr:kill-at (epoch seconds) has passed is
  terminated;
- an instance with that job tag but a missing or unparseable tickr:kill-at is never guessed at:
  it is listed in the heartbeat as unbounded and left alone (the launcher refuses to dispatch while
  one exists);
- for every terminated instance that carries tickr:run and tickr:dispatch, EC2's termination time
  (from StateTransitionReason, "(YYYY-MM-DD HH:MM:SS GMT)") is stored as
  <run>/dispatch/<dispatch>.end, written only when absent. The launcher writes the same value from
  the same field, so two writers can only write equal bytes; an end already stored is left as it is;
- every run ends with the heartbeat object: its time and what it saw and did.

Configuration comes from three named environment variables set by reaper.tf: REAPER_BUCKET,
REAPER_JOB and REAPER_HEARTBEAT_KEY. Nothing else of the environment is read.
"""

from __future__ import annotations

import calendar
import json
import os
import re
import time

LIVE = ("pending", "running", "stopping", "stopped")
RUN_RE = re.compile(r"l1/search/[0-9a-f]{8}/run/[a-z0-9][a-z0-9-]*")
TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*")
WHEN_RE = re.compile(r"\((\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) GMT\)")


def termination_time(reason: str) -> int | None:
    """EC2's termination time from StateTransitionReason, or None when it names none."""
    m = WHEN_RE.search(reason or "")
    return calendar.timegm(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")) if m else None


def instances(ec2, job: str) -> list[dict]:
    out: list[dict] = []
    for page in ec2.get_paginator("describe_instances").paginate(
        Filters=[{"Name": "tag:tickr:job", "Values": [job]}]
    ):
        for r in page["Reservations"]:
            out.extend(r["Instances"])
    return out


def sweep(ec2, s3, bucket: str, job: str, now: int) -> dict:
    """One pass: terminate the expired, record the ended, report the unbounded. -> the heartbeat."""
    hb: dict = {
        "time": now,
        "seen": [],
        "terminated": [],
        "unbounded": [],
        "ends_written": [],
        "errors": [],
    }
    for inst in instances(ec2, job):
        iid, state = inst["InstanceId"], inst["State"]["Name"]
        tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
        hb["seen"].append({"id": iid, "state": state, "kill_at": tags.get("tickr:kill-at")})
        if state in LIVE:
            ka = tags.get("tickr:kill-at", "")
            # ASCII digits only: str.isdigit() also accepts superscripts and other scripts
            if not (ka.isascii() and ka.isdigit()):
                hb["unbounded"].append(iid)
                continue
            if now >= int(ka):
                try:
                    ec2.terminate_instances(InstanceIds=[iid])
                    hb["terminated"].append(iid)
                except Exception as e:  # reported; the next minute tries again
                    hb["errors"].append(f"terminate {iid}: {type(e).__name__}")
        elif state == "terminated":
            run, tok = tags.get("tickr:run", ""), tags.get("tickr:dispatch", "")
            t = termination_time(inst.get("StateTransitionReason", ""))
            if not (RUN_RE.fullmatch(run) and TOKEN_RE.fullmatch(tok)) or t is None:
                continue  # no dispatch to record it for, or no time: nothing is guessed
            key = f"{run}/dispatch/{tok}.end"
            # Create-only (If-None-Match): an end stored already, by the launcher or an earlier
            # pass, is never rewritten.
            try:
                s3.put_object(Bucket=bucket, Key=key, Body=f"{t}\n".encode(), IfNoneMatch="*")
                hb["ends_written"].append(key)
            except Exception as e:
                code = getattr(e, "response", {}).get("Error", {}).get("Code")
                if code not in ("PreconditionFailed", "ConditionalRequestConflict"):
                    hb["errors"].append(f"end {key}: {code or type(e).__name__}")
    return hb


def handler(event, context, ec2=None, s3=None, now=None):
    bucket, job, hb_key = (
        os.environ["REAPER_BUCKET"],
        os.environ["REAPER_JOB"],
        os.environ["REAPER_HEARTBEAT_KEY"],
    )
    if ec2 is None or s3 is None:
        import boto3

        ec2, s3 = ec2 or boto3.client("ec2"), s3 or boto3.client("s3")
    hb = sweep(ec2, s3, bucket, job, int(now if now is not None else time.time()))
    s3.put_object(Bucket=bucket, Key=hb_key, Body=(json.dumps(hb, sort_keys=True) + "\n").encode())
    print(
        json.dumps(
            {k: hb[k] for k in ("time", "terminated", "unbounded", "ends_written", "errors")}
        )
    )
    return hb
