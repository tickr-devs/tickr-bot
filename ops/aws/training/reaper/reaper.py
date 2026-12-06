"""Cloud-side reaper of the pilot's training machines.

Runs every minute (EventBridge schedule, reaper.tf). It needs no machine, no Mac and no guest. It
acts only on an instance that carries BOTH tickr:job=<JOB> and tickr:owner=<OWNER> (the launcher
sets both on the instance in the fleet request; the IAM policy allows termination only with both):

- a live one whose tickr:kill-at (epoch seconds, ASCII digits) has passed is terminated;
- a live one with a missing or invalid tickr:kill-at is a fault: it is reported as unbounded and
  terminated at its EC2 launch time + FALLBACK seconds (a defined short bound, never "never");
- a termination that was requested or failed is tracked by its exact id, pass after pass, until EC2
  shows that instance terminated (the ids live in the heartbeat, which the next pass reads first).
  Only EC2 showing that exact id terminated, with its termination time, ends it. An id that was
  acknowledged as shutting-down and is then no longer listed is NOT ended: it is reported as
  vanished and stays pending (its dispatch keeps its full reservation) until a person finds
  positive evidence of its end. Elapsed time plus absence is never evidence;
- for every terminated one that carries tickr:run and tickr:dispatch, an end receipt is stored as
  <run>/dispatch/<dispatch>.end, written only when absent. The machine stays pending, with the
  termination time EC2 showed, until that receipt is durable: a 409 (a conflicting concurrent
  write) is retried at the next pass; a 412 (an object exists) counts only when the stored bytes
  are exactly the intended receipt, and other bytes stay an error for a person. Its bytes are
  {"instance", "run", "terminated_at", "token"} as sorted JSON and a newline: the run, token and
  instance it binds and EC2's termination time from StateTransitionReason, with no slack added.
  The launcher writes the same bytes from the same fields, so two writers can only write equal
  bytes.

An instance with the job tag but without the owner tag is listed as foreign and left alone.
Every run ends with the heartbeat object, written conditionally on the version this pass read
(If-Match its ETag, or If-None-Match when there was none), so an overlapping pass can never drop
the pending ids another pass wrote: the later writer fails and writes nothing. The function runs
with a reserved concurrency of 1 (reaper.tf); the apply stops when the account cannot reserve it.
Its "complete" is true only when the listing of every page succeeded; a launcher must not rely
on an incomplete pass. When the previous heartbeat (which holds the tracked ids) cannot be read,
the pass still terminates what is due but writes no heartbeat, so the old one, with its tracked
ids, stays and grows stale.

Configuration comes from five named environment variables set by reaper.tf: REAPER_BUCKET,
REAPER_JOB, REAPER_OWNER, REAPER_HEARTBEAT_KEY and REAPER_FALLBACK_SECONDS. Nothing else of the
environment is read.
"""

from __future__ import annotations

import calendar
import json
import os
import re
import time

LIVE = ("pending", "running", "stopping", "stopped")
GONE = ("shutting-down", "terminated")  # states an instance never leaves except to terminated
RUN_RE = re.compile(r"l1/search/[0-9a-f]{8}/run/[a-z0-9][a-z0-9-]*")
TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*")
WHEN_RE = re.compile(r"\((\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) GMT\)")


def termination_time(reason: str) -> int | None:
    """EC2's termination time from StateTransitionReason, or None when it names none."""
    m = WHEN_RE.search(reason or "")
    return calendar.timegm(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")) if m else None


def end_receipt(iid: str, run: str, token: str, t: int) -> bytes:
    """The one definition of an end receipt (the launcher builds the same bytes)."""
    d = {"instance": iid, "run": run, "terminated_at": t, "token": token}
    return (json.dumps(d, sort_keys=True) + "\n").encode()


def code_of(e: Exception) -> str:
    return getattr(e, "response", {}).get("Error", {}).get("Code") or type(e).__name__


def epoch(v) -> int | None:
    """An EC2 LaunchTime (datetime from boto3, or an ISO string) as epoch seconds."""
    if hasattr(v, "timestamp"):
        return int(v.timestamp())
    if isinstance(v, str):
        m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}:\d{2})(?:\.\d+)?(?:Z|\+00:00)", v)
        if m:
            when = time.strptime(m.group(1) + " " + m.group(2), "%Y-%m-%d %H:%M:%S")
            return calendar.timegm(when)
    return None


def listed(ec2, job: str) -> tuple[list[dict], int]:
    """Every instance with the job tag, all pages. -> (instances, pages); raises on any failure."""
    out: list[dict] = []
    pages = 0
    for page in ec2.get_paginator("describe_instances").paginate(
        Filters=[{"Name": "tag:tickr:job", "Values": [job]}]
    ):
        pages += 1
        for r in page["Reservations"]:
            out.extend(r["Instances"])
    return out, pages


def by_id(ec2, iid: str) -> dict | None:
    """One instance by its exact id; None when EC2 does not list it (no evidence of anything)."""
    try:
        r = ec2.describe_instances(InstanceIds=[iid])["Reservations"]
    except Exception as e:
        if code_of(e) == "InvalidInstanceID.NotFound":
            return None
        raise
    return r[0]["Instances"][0] if r and r[0]["Instances"] else None


def sweep(ec2, s3, bucket, job, owner, fallback, now, prev_pending, prev_ok) -> dict:
    """One pass. -> the heartbeat."""
    hb: dict = {
        "time": now,
        "complete": False,
        "pages": 0,
        "seen": [],
        "requested": [],
        "confirmed": [],
        "failed": [],
        "pending": {},
        "unbounded": [],
        "foreign": [],
        "ends_written": [],
        "ended_unseen": [],
        "vanished": [],
        "errors": [] if prev_ok else ["the previous heartbeat could not be read"],
    }
    pending = dict(prev_pending)

    def receipt(key, body) -> bool:
        """Store one end receipt create-only. -> True only when exactly these bytes are durable."""
        try:
            s3.put_object(Bucket=bucket, Key=key, Body=body, IfNoneMatch="*")
            hb["ends_written"].append(key)
            return True
        except Exception as e:
            c = code_of(e)
            if c not in ("PreconditionFailed", "412"):  # 409 and every other error: retried
                hb["errors"].append(f"end {key}: {c}")
                return False
        try:  # 412: an object exists; it counts only when it is these exact bytes
            have = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
        except Exception as e:
            hb["errors"].append(f"end {key}: exists, unreadable: {code_of(e)}")
            return False
        if have != body:
            hb["errors"].append(f"end {key}: exists with other bytes")
            return False
        return True

    def ended(iid, tags, inst, t=None, unseen=False):
        """An instance EC2 showed terminated (now, or at an earlier pass that recorded its time):
        store its end receipt when it names a dispatch, then confirm it. Until the receipt is
        durable the id stays pending with that time, so the next pass writes it again."""
        run, tok = tags.get("tickr:run", ""), tags.get("tickr:dispatch", "")
        if t is None:
            t = termination_time(inst.get("StateTransitionReason", ""))
        if RUN_RE.fullmatch(run) and TOKEN_RE.fullmatch(tok):
            if t is None:
                hb["errors"].append(f"end {iid}: terminated, but EC2 names no termination time")
                stored = False
            else:
                stored = receipt(f"{run}/dispatch/{tok}.end", end_receipt(iid, run, tok, t))
            if not stored:  # the receipt obligation stays with the id
                p = pending.setdefault(iid, {"why": "end receipt not stored", "since": now})
                p.update({"run": run, "token": tok})
                if t is not None:
                    p["terminated_at"] = t
                return
        hb["confirmed"].append(iid)
        pending.pop(iid, None)
        if unseen:
            hb["ended_unseen"].append(iid)

    def terminate(iid, tags, why):
        pending[iid] = {
            "run": tags.get("tickr:run", ""),
            "token": tags.get("tickr:dispatch", ""),
            "why": pending.get(iid, {}).get("why", why),
            "since": pending.get(iid, {}).get("since", now),
        }
        try:
            r = ec2.terminate_instances(InstanceIds=[iid]) or {}
            hb["requested"].append(iid)
            for x in r.get("TerminatingInstances") or []:
                if x.get("InstanceId") == iid and x.get("CurrentState", {}).get("Name") in GONE:
                    pending[iid].setdefault("ack", now)  # EC2 put it in shutting-down: one-way
        except Exception as e:  # the id stays pending: the next pass tries again
            hb["failed"].append(iid)
            hb["errors"].append(f"terminate {iid}: {code_of(e)}")

    try:
        insts, hb["pages"] = listed(ec2, job)
    except Exception as e:
        hb["errors"].append(f"listing: {code_of(e)}")
        insts = None
    seen_ids = set()
    for inst in insts or []:
        iid, state = inst["InstanceId"], inst["State"]["Name"]
        seen_ids.add(iid)
        tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
        hb["seen"].append({"id": iid, "state": state, "kill_at": tags.get("tickr:kill-at")})
        if tags.get("tickr:owner") != owner:
            hb["foreign"].append(iid)
            continue
        if state == "terminated":
            ended(iid, tags, inst)
        elif state == "shutting-down" and iid in pending:
            t = termination_time(inst.get("StateTransitionReason", ""))
            pending[iid].setdefault("ack", t if t is not None else now)
        elif state in LIVE:
            ka = tags.get("tickr:kill-at", "")
            if iid in pending:  # requested earlier and still live: sent again
                terminate(iid, tags, pending[iid].get("why", "tracked"))
            elif ka.isascii() and ka.isdigit():  # ASCII digits only
                if now >= int(ka):
                    terminate(iid, tags, f"kill-at {ka} passed")
            else:
                hb["unbounded"].append(iid)
                lt = epoch(inst.get("LaunchTime"))
                if lt is None:
                    hb["errors"].append(f"unbounded {iid}: no launch time")
                elif now >= lt + fallback:
                    terminate(iid, tags, f"no valid kill-at; launch + {fallback} s passed")
    for iid in sorted(set(pending) - seen_ids):  # tracked ids the listing did not show
        try:
            inst = by_id(ec2, iid)
        except Exception as e:
            hb["errors"].append(f"tracked {iid}: {code_of(e)}")
            continue
        if inst is None:
            p = pending[iid]
            ta = p.get("terminated_at")
            if type(ta) is int:
                # EC2 showed this exact id terminated at ta at an earlier pass; only its receipt
                # was not durable then: written again from that evidence
                tg = {"tickr:run": p.get("run", ""), "tickr:dispatch": p.get("token", "")}
                ended(iid, tg, {}, ta, unseen=True)
            else:
                # not listed is no evidence, even after an acknowledged shutdown: it stays
                # pending (the dispatch keeps its reservation) and is reported for a person
                hb["vanished"].append(iid)
            continue
        tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
        if inst["State"]["Name"] == "terminated":
            ended(iid, tags, inst)
        elif inst["State"]["Name"] in LIVE:
            terminate(iid, tags, pending[iid].get("why", "tracked"))
    hb["pending"] = pending
    hb["complete"] = insts is not None and prev_ok
    return hb


def handler(event, context, ec2=None, s3=None, now=None):
    bucket, job, owner, hb_key, fb = (
        os.environ["REAPER_BUCKET"],
        os.environ["REAPER_JOB"],
        os.environ["REAPER_OWNER"],
        os.environ["REAPER_HEARTBEAT_KEY"],
        int(os.environ["REAPER_FALLBACK_SECONDS"]),
    )
    if ec2 is None or s3 is None:
        import boto3

        ec2, s3 = ec2 or boto3.client("ec2"), s3 or boto3.client("s3")
    prev_pending, prev_ok, etag = {}, True, None
    try:
        # Listed first: only a listing tells "no heartbeat yet" from "unreadable" (a GET of a
        # missing key may answer 403). "None yet" only when the listing holds no such key; the
        # GET then reads only a listed key, and any error makes the pass write no heartbeat.
        r = s3.list_objects_v2(Bucket=bucket, Prefix=hb_key, MaxKeys=1)
        if any(o.get("Key") == hb_key for o in r.get("Contents") or []):
            o = s3.get_object(Bucket=bucket, Key=hb_key)
            etag = o["ETag"]
            prev = json.loads(o["Body"].read())
            prev_pending = prev.get("pending")
            if not isinstance(prev_pending, dict):
                prev_pending, prev_ok = {}, False
    except Exception:
        prev_ok = False
    t = int(now if now is not None else time.time())
    hb = sweep(ec2, s3, bucket, job, owner, fb, t, prev_pending, prev_ok)
    keys = ("time", "complete", "requested", "confirmed", "failed", "pending")
    keys += ("unbounded", "vanished", "errors")
    print(json.dumps({k: hb[k] for k in keys}, sort_keys=True))
    if not prev_ok:
        # The tracked ids of the last heartbeat are unknown: writing a new one would drop them.
        # The old heartbeat stays, grows stale, and the launcher refuses until a pass reads it.
        raise RuntimeError("the previous heartbeat could not be read; no heartbeat written")
    # Conditional on the version this pass read: a pass that overlapped another one and lost
    # writes nothing (it raises), so no pending id written by the other pass is dropped.
    cond = {"IfMatch": etag} if etag else {"IfNoneMatch": "*"}
    body = (json.dumps(hb, sort_keys=True) + "\n").encode()
    s3.put_object(Bucket=bucket, Key=hb_key, Body=body, **cond)
    return hb
