"""Cloud-side reaper of the pilot's training machines.

Runs every minute (EventBridge schedule, reaper.tf). It needs no machine, no Mac and no guest. It
acts only on an instance that carries BOTH tickr:job=<JOB> and tickr:owner=<OWNER> (the launcher
sets both on the instance in the fleet request; the IAM policy allows termination only with both):

- a live one whose tickr:kill-at (epoch seconds, ASCII digits) has passed is terminated;
- a live one with a missing or invalid tickr:kill-at is a fault: it is reported as unbounded and
  terminated at its EC2 launch time + FALLBACK seconds (a defined short bound, never "never");
- every pilot machine it sees gets a durable obligation under REAPER_OBLIGATION_PREFIX, written
  once and create-only: <id>.json is the identity FIRST seen (run, dispatch token, kill-at,
  launch time), <id>.term the termination time EC2 showed, <id>.done that the obligation is
  settled. Every pass lists them first, so the duty to end a machine and to record its end
  survives a heartbeat that could not be read or written, a machine first seen already shutting
  down (Spot, the guest), and a tag that later fades or changes: the end receipt is always
  written from the first-seen run and token, and a changed tag is reported as an error;
- a kill-at counts only when it is ASCII digits no later than the launch time + MAX_LIFE (a value
  in milliseconds is no bound); the earlier of the first-seen and the current one applies;
- a tracked id is followed by its exact id, pass after pass, until EC2 shows it terminated. Only
  EC2 showing that exact id terminated, with its termination time, ends it. An id no longer
  listed without a stored termination time is NOT ended: it is reported as vanished and stays
  pending (its dispatch keeps its full reservation) until a person finds positive evidence of
  its end. A terminated machine for which EC2 names no time is a distinct hold ("held"). Elapsed
  time plus absence is never evidence;
- for every terminated one whose first-seen identity names a run and a dispatch, an end receipt
  is stored as <run>/dispatch/<dispatch>.end, written only when absent. The machine stays pending
  until that receipt and its settle record are durable: a 409 (a conflicting concurrent write) is
  retried at the next pass; a 412 (an object exists) counts only when the stored bytes are
  exactly the intended receipt, and other bytes stay an error for a person. Its bytes are
  {"basis", "instance", "run", "terminated_at", "token"} as sorted JSON and a newline: the run,
  token and instance it binds and its end time with no slack added. basis "ec2": EC2's
  termination time from StateTransitionReason; the launcher writes the same bytes from the same
  fields, so two writers can only write equal bytes. basis "terminal_observed_by": a machine
  that shut itself down (its job's stop, its money cutoff, its watchdog) shows only "User
  initiated" with no date, so EC2 names no time; then, and only for a machine this reaper saw
  live first, the end is bounded from above by the first EC2 answer that showed it terminated
  (stored create-only as <id>.seen-end, bound to the instance and its dispatch: the clock after
  that answer, rounded up, plus one second). Only the reaper writes this basis. A time EC2 names
  wins while no receipt is stored; a stored receipt is never replaced. A shutting-down reading,
  a termination request or an absent instance is no end; a machine first seen already terminated
  without a time stays held.

An instance with the job tag but without the owner tag is listed as foreign and left alone.
Every run ends with the heartbeat object, written conditionally on the version this pass read
(If-Match its ETag, or If-None-Match when there was none), so an overlapping pass can never drop
the pending ids another pass wrote: the later writer fails and writes nothing. Two passes may
overlap (no reserved concurrency, a delivery twice, a retry): every other write is create-only and
adopts the bytes already stored, terminating twice is harmless, and the heartbeat's time is taken
after its read and before the EC2 listing, so a stored heartbeat never goes back in time.
Its "complete" is true only when the listing of every page and of every obligation succeeded; a
launcher must not rely on an incomplete pass. The heartbeat names its CONTRACT (layout version),
job, owner and max_life, which the launcher compares with its own before it trusts it. When the
previous heartbeat cannot be read, the pass still terminates what is due and stores the
obligations it finds, but writes no heartbeat, so the old one stays and grows stale.

Ownership comes from a stored obligation first: a machine once seen as the pilot's stays the
pilot's whatever its tags say later; only a machine never seen is judged by its owner tag. A pass
that finds the previous heartbeat older than REAPER_GAP_SECONDS stores that gap as its own object;
every later heartbeat lists every stored gap ("gaps"), so a launcher treats a dispatch alive
during a gap as unresolved until an exact-id read settles it. A gap that is due and not durable
holds the heartbeat (none is written, so the stale one keeps the gap's start for the next pass);
a heartbeat without an integer time counts as unreadable; a missing heartbeat while obligations
or gaps are stored is a gap from 0 (unknown start), never a clean restart.

Configuration comes from ten named environment variables set by reaper.tf: REAPER_BUCKET,
REAPER_JOB, REAPER_OWNER, REAPER_PILOT_PROFILE_ARN, REAPER_HEARTBEAT_KEY, REAPER_FALLBACK_SECONDS,
REAPER_OBLIGATION_PREFIX, REAPER_MAX_LIFE_SECONDS, REAPER_GAP_SECONDS and REAPER_PASS_SECONDS.
Nothing else of the environment is read.
"""

from __future__ import annotations

import calendar
import json
import math
import os
import re
import time

LIVE = ("pending", "running", "stopping", "stopped")
# the first tracking reason that means the tracking pass itself read the id terminated
READ_TERMINATED = "terminated without a termination time"
GONE = ("shutting-down", "terminated")  # states an instance never leaves except to terminated
CONTRACT = 4  # heartbeat and end receipt layout; a launcher refuses any other value
# A run a launcher starts: the l1/search runs, and the runs of the store's model layout under
# Models/Entry/<pin8>/ and Models/Exit/<pin8>/ (run/<tag> beside the pin's fits). Its end
# receipts are <run>/dispatch/<token>.end under the same root (reaper.tf grants exactly these).
RUN_RE = re.compile(r"(l1/search|Models/(Entry|Exit))/[0-9a-f]{8}/run/[a-z0-9][a-z0-9-]*")
TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*")
WHEN_RE = re.compile(r"\((\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) GMT\)")


def termination_time(reason: str) -> int | None:
    """EC2's termination time from StateTransitionReason, or None when it names none."""
    m = WHEN_RE.search(reason or "")
    return calendar.timegm(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")) if m else None


BASES = ("ec2", "terminal_observed_by")  # an end receipt's time: EC2's named time, or a bound


def end_receipt(iid: str, run: str, token: str, t: int, basis: str = "ec2") -> bytes:
    """The one definition of an end receipt (the launcher builds the same bytes for basis ec2).
    basis "ec2": t is the termination time EC2 names in StateTransitionReason. basis
    "terminal_observed_by": EC2 named no time (a shutdown from inside the machine says only "User
    initiated"); t is an UPPER BOUND, the time taken after the successful EC2 answer that first
    showed this exact id terminated (whole seconds, rounded up, plus one). Only the reaper writes
    that basis."""
    assert basis in BASES
    d = {"basis": basis, "instance": iid, "run": run, "terminated_at": t, "token": token}
    return (json.dumps(d, sort_keys=True) + "\n").encode()


def stored_receipt(b: bytes, iid: str, run: str, token: str, launch, now: int) -> bool:
    """A receipt another pass (or the launcher) already stored for THIS instance and dispatch: the
    earlier four-field layout, or the five-field one with a known basis, with an integer time not
    before the machine's launch when that is known and not after this pass (now). It stands as
    the receipt (create-only: the first writer wins) and the machine is settled from it; any
    other bytes keep the hold."""
    try:
        d = json.loads(b)
    except ValueError:
        return False
    if not isinstance(d, dict) or not (
        set(d) == {"instance", "run", "terminated_at", "token"}
        or (
            set(d) == {"basis", "instance", "run", "terminated_at", "token"} and d["basis"] in BASES
        )
    ):
        return False
    return (
        (d["instance"], d["run"], d["token"]) == (iid, run, token)
        and type(d["terminated_at"]) is int
        and (type(launch) is not int or d["terminated_at"] >= launch)
        and d["terminated_at"] <= now + 1
    )


def end_proof(d, iid: str, ident: dict, now: int) -> bool:
    """A stored first reading of this machine gone (<id>.seen-end) that may bound its end: complete,
    state terminated, the same instance and first-seen dispatch, and a time between the machine's
    first sighting and this pass. A record that says shutting-down, lacks its state, or names
    another dispatch or an impossible time is no evidence."""
    return (
        isinstance(d, dict)
        and set(d) == {"instance", "run", "token", "seen_at", "state"}
        and d["state"] == "terminated"
        and d["instance"] == iid
        and (d["run"], d["token"]) == (ident.get("run", ""), ident.get("token", ""))
        and type(d["seen_at"]) is int
        and (type(ident.get("first_seen")) is not int or d["seen_at"] >= ident["first_seen"])
        and d["seen_at"] <= now + 1
    )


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


def listed(ec2, job: str, profile: str) -> tuple[list[dict], int]:
    """Every instance with the job tag, and every instance of the pilot template's instance
    profile (its tags may be removed before the first pass), all pages of both, each instance
    once. -> (instances, pages); raises on any failure."""
    out: dict[str, dict] = {}
    pages = 0
    for flt in (
        {"Name": "tag:tickr:job", "Values": [job]},
        {"Name": "iam-instance-profile.arn", "Values": [profile]},
    ):
        for page in ec2.get_paginator("describe_instances").paginate(Filters=[flt]):
            pages += 1
            for r in page["Reservations"]:
                for i in r["Instances"]:
                    out.setdefault(i["InstanceId"], i)
    return list(out.values()), pages


def by_id(ec2, iid: str) -> dict | None:
    """One instance by its exact id; None when EC2 does not list it (no evidence of anything)."""
    try:
        r = ec2.describe_instances(InstanceIds=[iid])["Reservations"]
    except Exception as e:
        if code_of(e) == "InvalidInstanceID.NotFound":
            return None
        raise
    return r[0]["Instances"][0] if r and r[0]["Instances"] else None


def kill_bound(ka: str, lt: int | None, max_life: int) -> int | None:
    """A tickr:kill-at that is a plausible deadline for this machine, or None (invalid). Valid
    only as ASCII digits naming a time no later than the machine's EC2 launch time + max_life:
    a value in milliseconds, or any other far-future number, is no bound at all."""
    if not (ka.isascii() and ka.isdigit()) or lt is None:
        return None
    k = int(ka)
    return k if k <= lt + max_life else None


DENIED = ("UnauthorizedOperation", "AccessDenied", "AccessDeniedException")


def due_again(p) -> bool:
    """A pending entry whose termination was decided (requested, or seen ending). An entry kept
    only because a write or a read failed (an identity not yet durable, an id one exact read did
    not show) is no decision: the machine's bound is judged again."""
    if not isinstance(p, dict):
        return False
    if "kill" in p:
        return bool(p["kill"])
    w = str(p.get("why", ""))  # a heartbeat of the earlier contract: its termination reasons
    return w.startswith(("kill-at ", "no valid kill-at")) or "ack" in p


def dispatch_of(d: dict) -> bool:
    """Whether a stored identity (or a set of tags read as one) names a dispatch of a run."""
    return bool(RUN_RE.fullmatch(d.get("run", "")) and TOKEN_RE.fullmatch(d.get("token", "")))


def identity(iid: str, tags: dict, state: str, now: int, lt: int | None) -> dict:
    """What a pass first saw of a pilot machine: the duty to end it and to record its end is
    bound to these fields, never to the tags a later pass happens to see."""
    return {
        "instance": iid,
        "run": tags.get("tickr:run", ""),
        "token": tags.get("tickr:dispatch", ""),
        "kill_at": tags.get("tickr:kill-at", ""),
        "launch": lt,
        "first_seen": now,
        "first_state": state,
    }


def doc(d: dict) -> bytes:
    return (json.dumps(d, sort_keys=True) + "\n").encode()


def sweep(ec2, s3, cfg, now, prev_pending, prev_ok) -> dict:
    """One pass. -> the heartbeat."""
    bucket, job, owner, fallback = cfg["bucket"], cfg["job"], cfg["owner"], cfg["fallback"]
    profile = cfg["profile"]
    max_life, ob = cfg["max_life"], cfg["obligations"]
    hb: dict = {
        "contract": CONTRACT,
        "job": job,
        "owner": owner,
        "max_life": max_life,
        "time": now,
        "complete": False,
        "pages": 0,
        "seen": [],
        "requested": [],
        "confirmed": [],
        "failed": [],
        "pending": {},
        "watched": [],
        "unbounded": [],
        "foreign": [],
        "ends_written": [],
        "ended_unseen": [],
        "vanished": [],
        "held": [],
        "errors": [] if prev_ok else ["the previous heartbeat could not be read"],
    }
    pending = dict(prev_pending)
    idents: dict = {}  # iid -> identity first seen (durable object, or this pass's fallback)
    terms: dict = {}  # iid -> termination time EC2 showed at some pass (durable object)
    done: set = set()  # ids whose obligation is settled (durable .done object)
    later: dict = {}  # iid -> run and token tags seen after a first identity that named no dispatch
    gaps: list = []  # [from, to] of every stored gap
    gap, prev_time = cfg["gap"], cfg.get("prev_time")
    pass_s, clock = cfg["pass"], cfg["clock"]
    seen_end: dict = {}  # iid -> upper bound of its end from the first pass that read it gone
    bases: dict = {}  # iid -> basis of a time kept only in the heartbeat (receipt not stored)
    ob_ok = True

    def get(key) -> bytes:
        return s3.get_object(Bucket=bucket, Key=key)["Body"].read()

    def create(key, body, what) -> bytes | None:
        """Store `body` at `key` create-only. -> the durable bytes (ours, or the ones already
        there), or None when nothing could be confirmed (409 and every other error: retried)."""
        try:
            s3.put_object(Bucket=bucket, Key=key, Body=body, IfNoneMatch="*")
            return body
        except Exception as e:
            c = code_of(e)
            if c not in ("PreconditionFailed", "412"):
                hb["errors"].append(f"{what} {key}: {c}")
                return None
        try:
            return get(key)
        except Exception as e:
            hb["errors"].append(f"{what} {key}: exists, unreadable: {code_of(e)}")
            return None

    # The durable obligations: every pilot machine any pass has seen and not yet settled.
    try:
        keys, tok = [], None
        while True:
            kw = {"Bucket": bucket, "Prefix": ob, "MaxKeys": 1000}
            if tok:
                kw["ContinuationToken"] = tok
            r = s3.list_objects_v2(**kw)
            keys += [o["Key"] for o in r.get("Contents") or []]
            if not r.get("IsTruncated"):
                break
            tok = r.get("NextContinuationToken")
            if not tok:
                raise RuntimeError("truncated listing without a continuation token")
        for k in keys:
            name = k[len(ob) :]
            iid, _, ext = name.rpartition(".")
            if ext == "done":
                done.add(iid)
            elif ext == "seen-end":
                d = json.loads(get(k))
                if isinstance(d, dict) and d.get("instance") == iid:
                    seen_end[iid] = (
                        d  # judged by end_proof against the first-seen identity when used
                    )
            elif ext == "later":
                later[iid] = json.loads(get(k))
            elif name.startswith("gap-") and ext == "json":
                a_, b_ = name[len("gap-") : -len(".json")].split("-")
                gaps.append([int(a_), int(b_)])
        for k in keys:
            iid, _, ext = k[len(ob) :].rpartition(".")
            if iid in done or ext not in ("json", "term") or iid.startswith("gap-"):
                continue
            d = json.loads(get(k))
            if ext == "json":
                idents[iid] = d
            elif type(d.get("terminated_at")) is int:
                terms[iid] = d["terminated_at"]
    except Exception as e:
        ob_ok = False
        hb["errors"].append(f"obligations: {code_of(e)}")
    unstored: set = set()  # identities known only from the last heartbeat: stored again when seen
    for iid, p in prev_pending.items():  # the heartbeat's copy of what is not yet durable
        if iid in done or not isinstance(p, dict):
            continue
        if iid not in idents:
            idents[iid] = {
                "instance": iid,
                "run": p.get("run", ""),
                "token": p.get("token", ""),
                "kill_at": p.get("kill_at", ""),
                "launch": p.get("launch"),
                "first_seen": p.get("since", now),
                # the state the first sighting saw, kept in the heartbeat while the identity
                # object could not be stored; "tracked" when an older heartbeat kept none
                "first_state": p.get("first_state")
                if p.get("first_state") in LIVE + GONE
                else "tracked",
            }
            unstored.add(iid)
        if type(p.get("terminated_at")) is int:
            from_term = iid in terms  # a stored <iid>.term (EC2's named time) wins
            terms.setdefault(iid, p["terminated_at"])
            if p.get("basis") in BASES:  # the basis of that time, carried with it (a first reading,
                bases[iid] = p["basis"]  # not EC2's named time, keeps its basis on the retry)
            elif (
                not from_term
                and isinstance(seen_end.get(iid), dict)
                and seen_end[iid].get("seen_at") == p["terminated_at"]
                and end_proof(seen_end[iid], iid, idents.get(iid, {}), now + pass_s)
            ):
                # a heartbeat written before the basis was kept: a time with no .term that is the
                # stored first reading's bound came from that reading, not from EC2
                bases[iid] = "terminal_observed_by"
    for iid in done:
        pending.pop(iid, None)

    # A GAP: no heartbeat for longer than REAPER_GAP_SECONDS before this pass (the schedule
    # stopped, or every pass failed, e.g. a whole-store outage). A machine may have been ended in
    # it with nothing made durable. The gap is stored as its own create-only object and listed in
    # every later heartbeat, so a launcher treats a dispatch alive during it as unresolved until
    # an exact-id read of its machine settles it.
    # A missing heartbeat while obligations or gaps are stored is a gap of unknown start (0): the
    # history is never restarted clean. A gap that is due and not durable holds the heartbeat
    # (none is written: the old one, the only memory of the gap, stays and the next pass retries).
    if prev_time is None and cfg.get("prev_missing") and (idents or done or gaps):
        prev_time = 0
    if prev_time is None and cfg.get("prev_missing") and not ob_ok:
        # no heartbeat and the obligations unlisted: whether history exists cannot be told, so
        # nothing is written; a pass that lists them stores the gap from 0, or starts clean
        hb["hold"] = True
        hb["errors"].append("no heartbeat and the obligations could not be listed: history unknown")
    if prev_time is not None and now - prev_time > gap:
        if create(f"{ob}gap-{prev_time}-{now}.json", doc({"from": prev_time, "to": now}), "gap"):
            gaps.append([prev_time, now])
        else:
            hb["hold"] = True
        hb["errors"].append(f"gap: no heartbeat from {prev_time} to {now}")

    def remember(iid, tags, state, lt) -> dict:
        """The identity of a pilot machine: the stored one, else stored now (create-only)."""
        if iid not in idents or iid in unstored:
            mine = idents.get(iid) or identity(iid, tags, state, now, lt)
            have = create(f"{ob}{iid}.json", doc(mine), "obligation")
            idents[iid] = json.loads(have) if have is not None else mine
            if have is None:
                # not durable: the heartbeat carries it (pending) until a pass stores it
                track(iid, mine, pending.get(iid, {}).get("why", "identity not stored"))
            else:
                unstored.discard(iid)
                p0 = pending.get(iid, {})
                if p0.get("why") == "identity not stored" and not due_again(p0):
                    pending.pop(iid)  # durable now: the obligation object carries it
        ident = idents[iid]
        tagged = {"run": tags.get("tickr:run", ""), "token": tags.get("tickr:dispatch", "")}
        if not dispatch_of(ident) and dispatch_of(tagged) and iid not in later:
            # first seen without a dispatch, tagged with one now: never settled from either
            # alone; kept durable so every later pass and the end path see it
            seen = {"instance": iid, **tagged, "seen": now}
            have = create(f"{ob}{iid}.later", doc(seen), "later")
            later[iid] = json.loads(have) if have is not None else seen
        for k, tag in (("run", "tickr:run"), ("token", "tickr:dispatch")):
            if tags and tags.get(tag, "") != ident.get(k, ""):
                hb["errors"].append(
                    f"{iid}: {tag} is {tags.get(tag, '')!r}, first seen {ident.get(k, '')!r};"
                    " the first-seen value binds its end receipt"
                )
        return ident

    def track(iid, ident, why):
        p = pending.setdefault(iid, {"why": why, "since": now})
        p.update({k: ident.get(k) for k in ("run", "token", "kill_at", "launch", "first_state")})
        return p

    def settle(iid):
        if create(f"{ob}{iid}.done", doc({"instance": iid, "settled_at": now}), "settle"):
            done.add(iid)
            pending.pop(iid, None)
            hb["confirmed"].append(iid)
            return True
        p = track(iid, idents[iid], "settle record not stored")
        if iid in terms:
            p["terminated_at"] = terms[iid]  # the heartbeat keeps the evidence until it is settled
        return False

    def observe_gone(iid, read_at=None):
        """An EC2 answer showed this exact id TERMINATED (shutting-down is not yet the end), and
        read_at is the clock taken after that answer arrived: store the first such reading as an
        upper bound of its end, create-only (<iid>.seen-end), bound to the instance and to the
        dispatch of its first-seen identity. A reading an earlier pass made and kept only in its
        heartbeat counts as that earlier reading: its unstored bound, or the time it was first
        tracked because it was read terminated with no time (then the earlier pass's start plus
        REAPER_PASS_SECONDS, the longest that pass could have run)."""
        if iid in seen_end:
            return
        p0 = prev_pending.get(iid) if isinstance(prev_pending.get(iid), dict) else {}
        # whole seconds, rounded up, plus one for the rounding; None: no fresh reading this pass
        cands = [] if read_at is None else [math.ceil(read_at) + 1]
        if type(p0.get("seen_at")) is int:
            cands.append(p0["seen_at"])
        if p0.get("why") == READ_TERMINATED and type(p0.get("since")) is int:
            cands.append(p0["since"] + pass_s)
        if not cands:
            return
        seen_at = min(cands)
        ident = idents.get(iid, {})
        proof = {
            "instance": iid,
            "run": ident.get("run", ""),
            "token": ident.get("token", ""),
            "seen_at": seen_at,
            "state": "terminated",
        }
        have = create(f"{ob}{iid}.seen-end", doc(proof), "seen-end")
        try:
            h_ = json.loads(have) if have is not None else {}
        except ValueError:
            h_ = {}
        if end_proof(h_, iid, ident, now + pass_s):
            seen_end[iid] = h_["seen_at"]
        else:  # not durable: the heartbeat keeps it until a pass stores it
            p = pending.get(iid)
            if isinstance(p, dict):
                p["seen_at"] = seen_at

    def ended(iid, t=None, unseen=False):
        """EC2 showed this exact id terminated (now, or at an earlier pass that stored its time):
        store its end receipt from the FIRST-SEEN identity when that names a dispatch, then
        settle it. Until both are durable the id stays pending."""
        ident = idents[iid]
        run, tok = ident.get("run", ""), ident.get("token", "")
        if not dispatch_of(ident) and iid in later:
            # an incomplete first identity with a dispatch seen later: its end belongs to that
            # dispatch only if a person says so; an explicit unresolved state, never settled
            hb["held"].append(iid)
            hb["errors"].append(
                f"end {iid}: first seen without a dispatch,"
                f" later tagged {later[iid].get('token', '')!r}:"
                " unresolved until a person binds it"
            )
            p = track(iid, ident, "incomplete first identity")
            if t is not None:
                p["terminated_at"] = t
            if (
                iid not in terms
                and t is not None
                and create(f"{ob}{iid}.term", doc({"terminated_at": t}), "term") is not None
            ):
                terms[iid] = t
            return
        if t is None:
            t = terms.get(iid)
        elif iid not in terms:
            if create(f"{ob}{iid}.term", doc({"terminated_at": t}), "term") is not None:
                terms[iid] = t
        basis = bases.get(iid, "ec2") if t is not None and t == terms.get(iid) else "ec2"
        se = seen_end.get(iid)
        if isinstance(se, dict):  # a stored proof: whole, terminated, this identity's dispatch
            ok = end_proof(se, iid, ident, now + pass_s)
            se = se["seen_at"] if ok else None
            if not ok:
                hb["errors"].append(
                    f"end {iid}: its stored terminated reading is no evidence"
                    " (another dispatch, not terminated, incomplete or an impossible time)"
                )
        if t is None and ident.get("first_state") in LIVE and se is not None:
            # EC2 names no time (a shutdown from inside the machine), but this reaper saw the
            # machine live and then read it terminated: that first reading bounds its end
            t, basis = se, "terminal_observed_by"
        if RUN_RE.fullmatch(run) and TOKEN_RE.fullmatch(tok):
            if t is None:
                # a distinct hold: terminated, EC2 names no time, and no first reading of it gone
                # after a live sighting is durable; never backdated or guessed
                hb["held"].append(iid)
                hb["errors"].append(f"end {iid}: terminated, but EC2 names no termination time")
                track(iid, ident, "terminated without a termination time")
                return
            key = f"{run}/dispatch/{tok}.end"
            body = end_receipt(iid, run, tok, t, basis)
            have = create(key, body, "end")
            if (
                have is not None
                and have != body
                and stored_receipt(have, iid, run, tok, ident.get("launch"), now + pass_s)
            ):
                have = body  # a whole receipt of this machine and dispatch stands
            if have != body:
                if have is not None:
                    hb["errors"].append(f"end {key}: exists with other bytes")
                p = track(iid, ident, "end receipt not stored")
                p["terminated_at"] = t
                p["basis"] = basis
                return
            hb["ends_written"].append(key)
        if settle(iid) and unseen:
            hb["ended_unseen"].append(iid)

    def terminate(iid, ident, why):
        p = track(iid, ident, why)
        p["kill"] = True  # its end is due; only this makes a later pass end it again
        try:
            r = ec2.terminate_instances(InstanceIds=[iid]) or {}
            hb["requested"].append(iid)
            for x in r.get("TerminatingInstances") or []:
                if x.get("InstanceId") == iid and x.get("CurrentState", {}).get("Name") in GONE:
                    p.setdefault("ack", now)  # EC2 put it in shutting-down: one-way
        except Exception as e:  # the id stays pending: the next pass tries again
            hb["failed"].append(iid)
            hb["errors"].append(f"terminate {iid}: {code_of(e)}")
            if code_of(e) in DENIED:
                # the role may end only machines whose CURRENT tags carry the job and the owner:
                # a machine whose tags really changed is held for a person; its own shutdown
                # (the template's first line and the wrapper's deadline) still bounds it
                hb["held"].append(iid)
                hb["errors"].append(
                    f"terminate {iid}: denied by the ownership condition of the role: held;"
                    " its own shutdown bounds it"
                )

    def live(iid, tags, ident, lt):
        """A live pilot machine: terminated when tracked, past its bound, or unbounded past the
        fallback. The bound is the earlier of the first-seen and the current kill-at; a kill-at
        that is not a plausible deadline for this machine counts as missing."""
        if due_again(pending.get(iid)):  # its termination was requested earlier and it still lives
            terminate(iid, ident, pending[iid].get("why", "tracked"))
            return
        if pending.get(iid, {}).get("why") in ("unread", "not listed, no termination seen"):
            pending.pop(iid)  # seen alive again: a missed read decided nothing; its bound is judged
        lt = lt if lt is not None else ident.get("launch")
        ks = [
            kill_bound(v, lt, max_life)
            for v in (tags.get("tickr:kill-at", ""), ident.get("kill_at", ""))
        ]
        ks = [k for k in ks if k is not None]
        if ks:
            if now >= min(ks):
                terminate(iid, ident, f"kill-at {min(ks)} passed")
            else:
                hb["watched"].append(iid)
            return
        hb["unbounded"].append(iid)
        if lt is None:
            hb["errors"].append(f"unbounded {iid}: no launch time")
        elif now >= lt + fallback:
            terminate(iid, ident, f"no valid kill-at; launch + {fallback} s passed")

    try:
        insts, hb["pages"] = listed(ec2, job, profile)
        t_list = clock()  # after the whole listing answered: no reading in it is later
    except Exception as e:
        hb["errors"].append(f"listing: {code_of(e)}")
        insts = None
    seen_ids = set()
    for inst in insts or []:
        iid, state = inst["InstanceId"], inst["State"]["Name"]
        seen_ids.add(iid)
        tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
        hb["seen"].append({"id": iid, "state": state, "kill_at": tags.get("tickr:kill-at")})
        if iid in done:
            continue
        # Ownership comes from the stored obligation first: a machine this reaper has seen as the
        # pilot's stays the pilot's whatever its tags say now (any tag can fade, the owner tag
        # too). Only a machine never seen before is judged by its owner tag, or by the pilot
        # template's instance profile, which no other template uses and no tag change removes.
        pilot_profile = (inst.get("IamInstanceProfile") or {}).get("Arn") == profile
        if iid not in idents and tags.get("tickr:owner") != owner and not pilot_profile:
            hb["foreign"].append(iid)
            continue
        if tags.get("tickr:owner") != owner:
            hb["errors"].append(f"{iid}: its owner tag is gone or changed; its obligation stands")
        lt = epoch(inst.get("LaunchTime"))
        ident = remember(iid, tags, state, lt)
        if state == "terminated":
            observe_gone(iid, t_list)
            ended(iid, termination_time(inst.get("StateTransitionReason", "")))
        elif state == "shutting-down":
            # one-way to terminated: tracked by id from now on, whoever ended it
            p = track(iid, ident, pending.get(iid, {}).get("why", "seen shutting down"))
            t = termination_time(inst.get("StateTransitionReason", ""))
            p.setdefault("ack", t if t is not None else now)
        elif state in LIVE:
            live(iid, tags, ident, lt)
    for iid in sorted(set(idents) - seen_ids - done):  # obligations the listing did not show
        try:
            inst = by_id(ec2, iid)
            t_read = clock()
        except Exception as e:
            hb["errors"].append(f"tracked {iid}: {code_of(e)}")
            track(iid, idents[iid], "unread")
            continue
        if inst is None:
            observe_gone(iid)  # a terminated reading an earlier pass kept in its heartbeat
            se_ = seen_end.get(iid)
            se_ok = type(se_) is int or (
                isinstance(se_, dict) and end_proof(se_, iid, idents[iid], now + pass_s)
            )
            if iid in terms or (se_ok and idents[iid].get("first_state") in LIVE):
                # EC2 showed this exact id terminated at an earlier pass (stored); only its
                # receipt or settle record was not durable then: written from that evidence
                ended(iid, unseen=True)
            else:
                # not listed is no evidence, even after an acknowledged shutdown: it stays
                # pending (the dispatch keeps its reservation) and is reported for a person
                track(iid, idents[iid], "not listed, no termination seen")
                hb["vanished"].append(iid)
            continue
        tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
        state = inst["State"]["Name"]
        if state == "terminated":
            observe_gone(iid, t_read)
            ended(iid, termination_time(inst.get("StateTransitionReason", "")))
        elif state == "shutting-down":
            p = track(iid, idents[iid], pending.get(iid, {}).get("why", "seen shutting down"))
            p.setdefault("ack", now)
        elif state in LIVE:
            # listed no more under the job tag but alive: its first-seen bound still applies
            live(iid, {}, idents[iid], epoch(inst.get("LaunchTime")))
    hb["pending"] = pending
    hb["gaps"] = sorted(gaps)
    hb["complete"] = insts is not None and prev_ok and ob_ok
    return hb


def handler(event, context, ec2=None, s3=None, now=None):
    cfg = {
        "bucket": os.environ["REAPER_BUCKET"],
        "job": os.environ["REAPER_JOB"],
        "owner": os.environ["REAPER_OWNER"],
        "profile": os.environ["REAPER_PILOT_PROFILE_ARN"],
        "obligations": os.environ["REAPER_OBLIGATION_PREFIX"],
        "fallback": int(os.environ["REAPER_FALLBACK_SECONDS"]),
        "max_life": int(os.environ["REAPER_MAX_LIFE_SECONDS"]),
        "gap": int(os.environ["REAPER_GAP_SECONDS"]),
        "pass": int(os.environ["REAPER_PASS_SECONDS"]),
        "clock": (lambda: now) if now is not None else time.time,
    }
    hb_key = os.environ["REAPER_HEARTBEAT_KEY"]
    bucket = cfg["bucket"]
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
            if type(prev.get("time")) is int:
                # The gap is measured from the earlier of the body's time and the store's own
                # write time, so a body time ahead of the clock cannot hide a gap.
                lm = o.get("LastModified")
                written = int(lm.timestamp()) if hasattr(lm, "timestamp") else prev["time"]
                cfg["prev_time"] = min(prev["time"], written)
                if cfg["prev_time"] > int(now if now is not None else time.time()):
                    prev_ok = False  # a heartbeat from the future: no gap can be told from it
            else:  # without its time the gap since it cannot be told: unreadable
                prev_ok = False
        else:
            cfg["prev_missing"] = True
    except Exception:
        prev_ok = False
    t = int(now if now is not None else time.time())
    hb = sweep(ec2, s3, cfg, t, prev_pending, prev_ok)
    keys = ("time", "complete", "requested", "confirmed", "failed", "pending")
    keys += ("unbounded", "vanished", "held", "gaps", "errors")
    print(json.dumps({k: hb[k] for k in keys}, sort_keys=True))
    if hb.get("hold"):
        raise RuntimeError(
            "a gap could not be stored; no heartbeat written (the next pass retries)"
        )
    if not prev_ok:
        # The heartbeat cannot be replaced conditionally on a version this pass did not read.
        # The old one stays and grows stale, so the launcher refuses; every obligation this pass
        # found or created is in its own object and is read again by the next pass.
        raise RuntimeError("the previous heartbeat could not be read; no heartbeat written")
    # Conditional on the version this pass read: a pass that overlapped another one and lost
    # writes nothing (it raises), so no pending id written by the other pass is dropped.
    cond = {"IfMatch": etag} if etag else {"IfNoneMatch": "*"}
    body = (json.dumps(hb, sort_keys=True) + "\n").encode()
    s3.put_object(Bucket=bucket, Key=hb_key, Body=body, **cond)
    return hb
