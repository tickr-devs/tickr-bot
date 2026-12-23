"""Cloud-side reaper of the pilot's training machines (ops/aws/training/reaper/reaper.py).

Run offline against in-memory EC2 and S3 stand-ins. It acts only on machines with both the job
and the owner tag: past kill-at, or without a valid kill-at past launch + fallback, they are
terminated; a requested or failed termination stays tracked by id until EC2 shows the machine
terminated; end receipts bind run, token and instance and are create-only; a pass whose listing
failed says so; a pass that cannot read the last heartbeat writes none.
"""

import importlib.util
import json
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("reaper", ROOT / "ops/aws/training/reaper/reaper.py")
reaper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reaper)

NOW = 1_800_000_000
RUN = "l1/search/45dc0627/run/search-plan-xs1-p1"
HB = "jobs/train/reaper-heartbeat"
OB = "jobs/train/reaper-obligations/"
FALLBACK = 3600
MAX_LIFE = 86400
GAP = 180
PASS = 50


class ClientError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class FakeEC2:
    def __init__(self, instances, fail_terminate=0, fail_page=None, hidden=()):
        self.instances, self.terminated = instances, []
        self.fail_terminate, self.fail_page, self.hidden = fail_terminate, fail_page, set(hidden)

    def get_paginator(self, name):
        assert name == "describe_instances"
        ec2 = self

        class P:
            def paginate(self, Filters):
                (f,) = Filters
                if f == {"Name": "tag:tickr:job", "Values": ["train"]}:
                    sel = lambda i: {"Key": "tickr:job", "Value": "train"} in i.get("Tags", [])  # noqa: E731
                else:
                    assert f == {"Name": "iam-instance-profile.arn", "Values": [PILOT_PROFILE]}
                    sel = lambda i: i.get("IamInstanceProfile", {}).get("Arn") == PILOT_PROFILE  # noqa: E731
                mine = [i for i in ec2.instances if sel(i) and i["InstanceId"] not in ec2.hidden]
                for n, i in enumerate(mine):  # one instance a page
                    if ec2.fail_page == n and f["Name"] == "tag:tickr:job":
                        raise ClientError("RequestLimitExceeded")
                    yield {"Reservations": [{"Instances": [i]}]}

        return P()

    def describe_instances(self, InstanceIds):
        (iid,) = InstanceIds
        found = [i for i in self.instances if i["InstanceId"] == iid and iid not in self.hidden]
        if not found:
            raise ClientError("InvalidInstanceID.NotFound")
        return {"Reservations": [{"Instances": found}]}

    def terminate_instances(self, InstanceIds):
        if self.fail_terminate:
            self.fail_terminate -= 1
            raise ClientError("UnauthorizedOperation")
        self.terminated.extend(InstanceIds)
        for i in self.instances:
            if i["InstanceId"] in InstanceIds:
                i["State"]["Name"] = "shutting-down"
        return {
            "TerminatingInstances": [
                {"InstanceId": x, "CurrentState": {"Name": "shutting-down"}} for x in InstanceIds
            ]
        }


class FakeS3:
    def __init__(self, fail_get=False, fail_list=False, fail_put=(), conflict_put=()):
        self.objects, self.puts, self.fail_get = {}, [], fail_get
        self.fail_list, self.fail_put, self.conflict_put = (
            fail_list,
            set(fail_put),
            set(conflict_put),
        )
        self.etags, self.n, self.page = {}, 0, 2  # two keys a listing page

    def put_object(self, Bucket, Key, Body, IfNoneMatch=None, IfMatch=None):
        assert Bucket == "b"
        self.puts.append(Key)
        if Key in self.fail_put:
            raise ClientError("InternalError")
        if Key in self.conflict_put:
            raise ClientError("ConditionalRequestConflict")  # 409: a concurrent conditional write
        if IfNoneMatch == "*" and Key in self.objects:
            raise ClientError("PreconditionFailed")
        seeded = '"seeded"' if Key in self.objects else None  # an object a test placed directly
        if IfMatch is not None and self.etags.get(Key, seeded) != IfMatch:
            raise ClientError("PreconditionFailed")
        self.n += 1
        self.objects[Key], self.etags[Key] = Body, f'"v{self.n}"'

    def list_objects_v2(self, Bucket, Prefix, MaxKeys, ContinuationToken=None):
        assert Bucket == "b"
        if self.fail_list is True or (self.fail_list and Prefix.startswith(self.fail_list)):
            raise ClientError("AccessDenied")
        allk = sorted(k for k in self.objects if k.startswith(Prefix))
        start = int(ContinuationToken or 0)
        ks = allk[start : start + min(MaxKeys, self.page)]
        r = {"Contents": [{"Key": k} for k in ks]} if ks else {"KeyCount": 0}
        if start + len(ks) < len(allk):
            r.update(IsTruncated=True, NextContinuationToken=str(start + len(ks)))
        return r

    def get_object(self, Bucket, Key):
        assert Bucket == "b"
        if self.fail_get:
            raise ClientError("AccessDenied")
        if Key not in self.objects:
            raise ClientError("AccessDenied")  # S3 without list permission answers 403
        body = self.objects[Key]

        class B:
            def read(self):
                return body

        o = {"Body": B(), "ETag": self.etags.get(Key, '"seeded"')}
        if Key in getattr(self, "lastmod", {}):  # the store's own write time, when a test sets it
            o["LastModified"] = datetime.fromtimestamp(self.lastmod[Key], UTC)
        return o


def inst(iid, state, job="train", owner="pilot", kill_at=None, run=None, token=None, reason=""):
    tags = [{"Key": "tickr:job", "Value": job}]
    for k, v in (
        ("tickr:owner", owner),
        ("tickr:kill-at", kill_at),
        ("tickr:run", run),
        ("tickr:dispatch", token),
    ):
        if v is not None:
            tags.append({"Key": k, "Value": v})
    return {
        "InstanceId": iid,
        "State": {"Name": state},
        "Tags": tags,
        "StateTransitionReason": reason,
        "LaunchTime": "2027-01-15T07:00:00+00:00",  # NOW - 3600
    }


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("REAPER_BUCKET", "b")
    monkeypatch.setenv("REAPER_JOB", "train")
    monkeypatch.setenv("REAPER_OWNER", "pilot")
    monkeypatch.setenv("REAPER_PILOT_PROFILE_ARN", PILOT_PROFILE)
    monkeypatch.setenv("REAPER_HEARTBEAT_KEY", HB)
    monkeypatch.setenv("REAPER_FALLBACK_SECONDS", str(FALLBACK))
    monkeypatch.setenv("REAPER_OBLIGATION_PREFIX", OB)
    monkeypatch.setenv("REAPER_MAX_LIFE_SECONDS", str(MAX_LIFE))
    monkeypatch.setenv("REAPER_GAP_SECONDS", str(GAP))
    monkeypatch.setenv("REAPER_PASS_SECONDS", str(PASS))


def run(ec2, s3, now=NOW):
    return reaper.handler({}, None, ec2=ec2, s3=s3, now=now)


def test_a_machine_past_its_kill_at_is_terminated_and_one_before_it_is_not(env):
    ec2, s3 = (
        FakeEC2(
            [
                inst("i-old", "running", kill_at=str(NOW)),
                inst("i-new", "running", kill_at=str(NOW + 1)),
                inst("i-boot", "pending", kill_at=str(NOW - 5)),
            ]
        ),
        FakeS3(),
    )
    hb = run(ec2, s3)
    assert ec2.terminated == ["i-old", "i-boot"] and hb["requested"] == ["i-old", "i-boot"]
    assert (
        hb["complete"] is True and hb["pages"] == 3 and sorted(hb["pending"]) == ["i-boot", "i-old"]
    )


def test_a_requested_termination_is_tracked_until_ec2_shows_it_terminated(env):
    m = inst("i-old", "running", kill_at="1", run=RUN, token="t1")
    ec2, s3 = FakeEC2([m]), FakeS3()
    assert "i-old" in run(ec2, s3)["pending"]
    hb = run(ec2, s3, NOW + 60)  # shutting-down: still pending, not sent again
    assert "i-old" in hb["pending"] and ec2.terminated == ["i-old"]
    m["State"]["Name"], m["StateTransitionReason"] = "terminated", "User (2027-01-15 08:01:00 GMT)"
    hb = run(ec2, s3, NOW + 120)
    assert hb["pending"] == {} and hb["confirmed"] == ["i-old"]
    assert json.loads(s3.objects[RUN + "/dispatch/t1.end"]) == {
        "basis": "ec2",
        "instance": "i-old",
        "run": RUN,
        "terminated_at": NOW + 60,
        "token": "t1",
    }


def test_a_failed_termination_keeps_the_liability_open_and_is_sent_again(env):
    ec2, s3 = FakeEC2([inst("i-x", "running", kill_at="1")], fail_terminate=2), FakeS3()
    hb = run(ec2, s3)
    assert hb["failed"] == ["i-x"] and "i-x" in hb["pending"] and ec2.terminated == []
    assert hb["errors"][0] == "terminate i-x: UnauthorizedOperation" and HB in s3.objects
    assert hb["held"] == ["i-x"] and "denied by the ownership condition" in hb["errors"][1]
    hb = run(ec2, s3, NOW + 60)
    assert hb["failed"] == ["i-x"] and hb["pending"]["i-x"]["since"] == NOW
    hb = run(ec2, s3, NOW + 120)
    assert hb["requested"] == ["i-x"] and "i-x" in hb["pending"] and ec2.terminated == ["i-x"]


def test_a_tracked_machine_the_listing_no_longer_shows_is_read_by_its_id(env):
    m = inst("i-x", "running", kill_at="1", run=RUN, token="t2")
    ec2, s3 = FakeEC2([m]), FakeS3()
    run(ec2, s3)
    ec2.hidden = {"i-x"}  # gone from the listing and from a read by id: no evidence
    hb = run(ec2, s3, NOW + 60)
    assert "i-x" in hb["pending"] and hb["confirmed"] == []
    ec2.hidden = set()
    ec2.instances = [m]
    m["State"]["Name"], m["StateTransitionReason"] = "terminated", "User (2027-01-15 08:00:30 GMT)"
    m["Tags"] = [t for t in m["Tags"] if t["Key"] != "tickr:job"]  # read by its id only
    hb = run(ec2, s3, NOW + 120)
    assert (
        hb["pending"] == {}
        and hb["confirmed"] == ["i-x"]
        and RUN + "/dispatch/t2.end" in s3.objects
    )


def test_a_delayed_sweep_still_terminates_and_records(env):
    ec2, s3 = FakeEC2([inst("i-late", "running", kill_at=str(NOW))]), FakeS3()
    hb = run(ec2, s3, NOW + 3 * 3600)  # the schedule missed three hours
    assert hb["requested"] == ["i-late"] and hb["time"] == NOW + 3 * 3600 and hb["complete"]


def test_a_late_visible_machine_beside_an_unrelated_one_after_a_missed_sweep(env):
    tok = "xs1-e1-a1-fleet-r1"
    mine = inst("i-mine", "running", kill_at=str(NOW), run=RUN, token=tok)
    other = inst("i-other", "running", owner=None, kill_at=str(NOW), token=tok)
    ec2, s3 = FakeEC2([mine, other], hidden={"i-mine"}), FakeS3()
    hb = run(ec2, s3, NOW + 3 * 3600)  # missed passes; the machine is not listed yet
    assert ec2.terminated == [] and hb["foreign"] == ["i-other"] and hb["pending"] == {}
    assert not [k for k in s3.objects if k.endswith(".end")]  # an empty listing is no end
    ec2.hidden = set()
    hb = run(ec2, s3, NOW + 3 * 3600 + 60)  # it becomes visible: only it is acted upon
    assert ec2.terminated == ["i-mine"] and list(hb["pending"]) == ["i-mine"]
    assert hb["foreign"] == ["i-other"]
    mine["State"]["Name"] = "terminated"
    mine["StateTransitionReason"] = "User initiated (2027-01-15 11:01:00 GMT)"
    hb = run(ec2, s3, NOW + 3 * 3600 + 120)  # the end receipt only once EC2 shows it terminated
    assert hb["pending"] == {} and hb["confirmed"] == ["i-mine"]
    assert s3.objects[RUN + "/dispatch/" + tok + ".end"] == reaper.end_receipt(
        "i-mine", RUN, tok, NOW + 3 * 3600 + 60
    )
    assert ec2.terminated == ["i-mine"]


def test_an_acknowledged_id_that_vanishes_is_no_evidence_and_stays_pending(env):
    tok = "xs1-e1-a1-fleet-r1"
    a = inst("i-a", "running", kill_at=str(NOW), run=RUN, token=tok)
    ec2, s3 = FakeEC2([a]), FakeS3()
    hb = run(ec2, s3)  # terminate accepted: EC2 answers shutting-down for this exact id
    assert hb["pending"]["i-a"]["ack"] == NOW
    ec2.hidden = {"i-a"}  # the reaper is down for hours; EC2 drops the instance unseen
    for k in (4, 8, 48):  # elapsed time plus absence never ends it: no receipt, no backdated time
        hb = run(ec2, s3, NOW + k * 3600)
        assert (
            list(hb["pending"]) == ["i-a"] and hb["vanished"] == ["i-a"] and hb["confirmed"] == []
        )
    assert RUN + "/dispatch/" + tok + ".end" not in s3.objects


def test_a_pending_id_without_an_acknowledged_shutdown_stays_for_a_person(env):
    a = inst("i-b", "running", kill_at=str(NOW), run=RUN, token="xs1-e1-a1-fleet-r2")
    ec2, s3 = FakeEC2([a], fail_terminate=1), FakeS3()
    hb = run(ec2, s3)  # the terminate fails: no acknowledgement
    assert hb["failed"] == ["i-b"] and "ack" not in hb["pending"]["i-b"]
    ec2.hidden = {"i-b"}
    for k in range(1, 4):  # not listed, never acknowledged: no evidence, it stays pending
        hb = run(ec2, s3, NOW + k * 3600)
        assert list(hb["pending"]) == ["i-b"] and hb["confirmed"] == []
    assert not [k for k in s3.objects if k.endswith(".end")]


def test_a_listed_shutting_down_machine_acknowledges_with_ec2s_time(env):
    a = inst("i-c", "running", kill_at=str(NOW), run=RUN, token="xs1-e1-a1-fleet-r3")
    ec2, s3 = FakeEC2([a], fail_terminate=1), FakeS3()
    run(ec2, s3)
    a["State"]["Name"] = "shutting-down"
    a["StateTransitionReason"] = "User initiated (2027-01-15 08:00:30 GMT)"
    hb = run(ec2, s3, NOW + 60)
    assert hb["pending"]["i-c"]["ack"] == NOW + 30


def test_a_pilot_machine_without_a_valid_kill_at_gets_the_fallback_from_its_launch(env):
    bad = ["", "soon", "-5", "²", "１２"]
    ms = [inst(f"i-{n}", "running", kill_at=v or None) for n, v in enumerate(bad)]
    ec2, s3 = FakeEC2(ms), FakeS3()
    hb = run(ec2, s3, NOW - 1)  # launch + 3599 s: reported, not yet terminated
    assert hb["unbounded"] == [f"i-{n}" for n in range(5)] and ec2.terminated == []
    hb = run(ec2, s3, NOW)  # launch + FALLBACK
    assert ec2.terminated == [f"i-{n}" for n in range(5)] and hb["unbounded"] == hb["requested"]


def test_an_unrelated_train_machine_is_left_alone(env):
    ec2, s3 = (
        FakeEC2([inst("i-other", "running", owner=None), inst("i-auto", "running", owner="auto")]),
        FakeS3(),
    )
    hb = run(ec2, s3, NOW + 10**6)
    assert ec2.terminated == [] and hb["foreign"] == ["i-other", "i-auto"] and hb["unbounded"] == []


def test_a_failed_listing_page_makes_the_pass_incomplete(env):
    ec2 = FakeEC2([inst("i-a", "running", kill_at="1"), inst("i-b", "running")], fail_page=1)
    hb = run(ec2, FakeS3())
    assert hb["complete"] is False and hb["errors"] == ["listing: RequestLimitExceeded"]


def test_an_unreadable_last_heartbeat_writes_no_heartbeat(env):
    ec2, s3 = FakeEC2([inst("i-a", "running", kill_at="1")]), FakeS3(fail_get=True)
    s3.objects[HB] = b'{"pending": {}}'
    with pytest.raises(RuntimeError):
        run(ec2, s3)
    assert ec2.terminated == ["i-a"] and s3.objects[HB] == b'{"pending": {}}'


def test_an_unlistable_heartbeat_writes_no_heartbeat(env):
    ec2, s3 = FakeEC2([inst("i-a", "running", kill_at="1")]), FakeS3(fail_list=True)
    with pytest.raises(RuntimeError):
        run(ec2, s3)
    assert ec2.terminated == ["i-a"] and HB not in s3.objects


def test_the_first_pass_writes_a_heartbeat_though_a_get_of_it_would_answer_403(env):
    ec2, s3 = FakeEC2([]), FakeS3()  # the fake answers 403 to a GET of a missing key
    hb = run(ec2, s3)
    assert hb["complete"] and hb["errors"] == [] and HB in s3.objects


def test_a_terminated_machine_stays_pending_until_its_receipt_is_durable(env):
    tok = "xs1-e1-a1-fleet-r4"
    key = RUN + "/dispatch/" + tok + ".end"
    t = "User initiated (2027-01-15 08:00:10 GMT)"
    ec2 = FakeEC2([inst("i-d", "terminated", kill_at=str(NOW), run=RUN, token=tok, reason=t)])
    s3 = FakeS3(fail_put={key})
    hb = run(ec2, s3)  # EC2 shows it terminated at NOW + 10; the receipt write fails
    assert hb["pending"]["i-d"]["terminated_at"] == NOW + 10 and hb["confirmed"] == []
    ec2.hidden = {"i-d"}  # EC2 stops listing it before the receipt is durable
    hb = run(ec2, s3, NOW + 2 * 3600)
    assert list(hb["pending"]) == ["i-d"] and key not in s3.objects and hb["vanished"] == []
    s3.fail_put = set()
    hb = run(ec2, s3, NOW + 2 * 3600 + 60)  # written from the time EC2 showed, never a later one
    assert hb["pending"] == {} and hb["ended_unseen"] == ["i-d"]
    assert s3.objects[key] == reaper.end_receipt("i-d", RUN, tok, NOW + 10)


def test_a_409_on_the_receipt_is_retried_not_taken_as_stored(env):
    tok = "xs1-e1-a1-fleet-r6"
    key = RUN + "/dispatch/" + tok + ".end"
    t = "User initiated (2027-01-15 08:00:00 GMT)"
    ec2 = FakeEC2([inst("i-f", "terminated", run=RUN, token=tok, reason=t)])
    s3 = FakeS3(conflict_put={key})
    hb = run(ec2, s3)
    assert list(hb["pending"]) == ["i-f"] and key not in s3.objects
    assert hb["errors"] == [f"end {key}: ConditionalRequestConflict"]
    s3.conflict_put = set()
    hb = run(ec2, s3, NOW + 60)
    assert hb["pending"] == {} and hb["confirmed"] == ["i-f"] and key in s3.objects


def test_a_412_counts_only_when_the_stored_receipt_is_the_same_bytes(env):
    tok = "xs1-e1-a1-fleet-r7"
    key = RUN + "/dispatch/" + tok + ".end"
    t = "User initiated (2027-01-15 08:00:00 GMT)"
    ec2 = FakeEC2([inst("i-g", "terminated", run=RUN, token=tok, reason=t)])
    s3 = FakeS3()
    s3.objects[key] = reaper.end_receipt("i-g", RUN, tok, NOW)  # the launcher wrote it first
    hb = run(ec2, s3)
    assert hb["pending"] == {} and hb["confirmed"] == ["i-g"] and hb["errors"] == []
    s3b = FakeS3()
    s3b.objects[key] = reaper.end_receipt("i-other", RUN, tok, NOW - 999)  # foreign bytes
    hb = run(FakeEC2([inst("i-g", "terminated", run=RUN, token=tok, reason=t)]), s3b)
    assert list(hb["pending"]) == ["i-g"] and hb["confirmed"] == []
    assert hb["errors"] == [f"end {key}: exists with other bytes"]


def test_an_overlapping_pass_writes_no_heartbeat_and_drops_no_pending_id(env):
    a = inst("i-h", "running", kill_at=str(NOW), run=RUN, token="xs1-e1-a1-fleet-r8")
    ec2, s3 = FakeEC2([a]), FakeS3()
    run(ec2, s3)  # first heartbeat: i-h pending
    before = s3.objects[HB]
    real_get = s3.get_object

    def get_then_other_pass_writes(Bucket, Key):
        o = real_get(Bucket, Key)
        if Key == HB:  # another pass writes its heartbeat after this pass read the old one
            s3.n += 1
            s3.objects[HB] = before.replace(b'"pending"', b'"pending_other"', 0)
            s3.etags[HB] = f'"v{s3.n}"'
        return o

    s3.get_object = get_then_other_pass_writes
    with pytest.raises(ClientError):
        run(ec2, s3, NOW + 60)
    assert s3.objects[HB] == before  # the other pass's heartbeat stands; this one wrote nothing


def test_a_non_integer_acknowledgement_is_no_evidence(env):
    ec2, s3 = FakeEC2([]), FakeS3()
    p = {"run": RUN, "token": "xs1-e1-a1-fleet-r5", "why": "x", "since": NOW, "ack": True}
    s3.objects[HB] = json.dumps({"pending": {"i-e": p}, "time": NOW}).encode()
    hb = run(ec2, s3, NOW + 10**6)
    assert list(hb["pending"]) == ["i-e"] and hb["confirmed"] == []


def test_an_end_receipt_is_written_once(env):
    t = "User initiated (2027-01-15 08:00:00 GMT)"
    ec2, s3 = (
        FakeEC2(
            [inst("i-a", "terminated", kill_at="1", run=RUN, token="xs1-e1-a1-fleet-r1", reason=t)]
        ),
        FakeS3(),
    )
    hb = run(ec2, s3)
    key = RUN + "/dispatch/xs1-e1-a1-fleet-r1.end"
    assert hb["ends_written"] == [key]
    assert s3.objects[key] == reaper.end_receipt("i-a", RUN, "xs1-e1-a1-fleet-r1", NOW)
    hb2 = run(ec2, s3)  # settled: a later pass that still lists it writes nothing for it
    assert hb2["ends_written"] == [] and hb2["errors"] == [] and s3.puts.count(key) == 1
    assert hb2["confirmed"] == [] and hb2["pending"] == {}


def test_no_end_is_written_without_a_time_or_a_valid_run_and_token(env):
    ok = "Service initiated (2027-01-15 08:00:00 GMT)"
    ec2 = FakeEC2(
        [
            inst("i-notime", "terminated", run=RUN, token="t1", reason="Service initiated"),
            inst("i-norun", "terminated", token="t2", reason=ok),
            inst("i-badrun", "terminated", run="../x", token="t3", reason=ok),
            inst("i-badtok", "terminated", run=RUN, token="a/b", reason=ok),
            inst("i-foreign", "terminated", owner=None, run=RUN, token="t4", reason=ok),
        ]
    )
    s3 = FakeS3()
    hb = run(ec2, s3)
    assert hb["ends_written"] == [] and not [k for k in s3.objects if k.endswith(".end")]
    # a dispatch machine EC2 shows terminated without a time keeps its receipt obligation
    assert list(hb["pending"]) == ["i-notime"] and "names no termination time" in hb["errors"][0]
    assert hb["held"] == ["i-notime"]  # a distinct hold, never a guessed time


@pytest.mark.parametrize(
    "root", ["Models/Exit/22932bdc/run/plan-x4", "Models/Entry/ae11f791/run/plan-e2-c2"]
)
def test_a_run_under_the_model_roots_gets_its_end_receipt_under_that_run(env, root):
    t = "User initiated (2027-01-15 08:00:00 GMT)"
    ec2 = FakeEC2([inst("i-m", "terminated", kill_at="1", run=root, token="t-r1", reason=t)])
    s3 = FakeS3()
    hb = run(ec2, s3)
    key = root + "/dispatch/t-r1.end"
    assert hb["ends_written"] == [key] and hb["errors"] == []
    assert s3.objects[key] == reaper.end_receipt("i-m", root, "t-r1", NOW)


@pytest.mark.parametrize(
    "bad",
    [
        "Models/Train/22932bdc/run/x",
        "Models/Exit/22932bd/run/x",
        "Models/Exit/22932bdc/fits/x",
        "Models/Exit/22932bdc/run/X",
        "Processed/Datasets/8e1d2eb5/run/x",
        "x/Models/Exit/22932bdc/run/y",
    ],
)
def test_a_run_of_any_other_root_gets_no_receipt(env, bad):
    t = "User initiated (2027-01-15 08:00:00 GMT)"
    ec2 = FakeEC2([inst("i-o", "terminated", kill_at="1", run=bad, token="t-r1", reason=t)])
    s3 = FakeS3()
    hb = run(ec2, s3)
    assert hb["ends_written"] == [] and not [k for k in s3.objects if k.endswith(".end")]


def test_the_receipt_rights_cover_exactly_the_run_roots():
    tf = (ROOT / "ops/aws/training/reaper.tf").read_text()
    roots = re.findall(r'arn\}/([^"]*)/run/\*/dispatch/\*\.end"', tf)
    assert sorted(set(roots)) == ["Models/Entry/*", "Models/Exit/*", "l1/search/*"]
    assert len(roots) == 6  # read and write, each for the three roots


def test_the_parsers():
    assert reaper.termination_time("User initiated (1970-01-01 00:01:40 GMT)") == 100
    assert reaper.termination_time("Server.SpotInstanceTermination") is None
    assert reaper.epoch("1970-01-01T00:01:40.000Z") == 100 and reaper.epoch("soon") is None


def test_the_iam_policy_limits_the_reaper():
    tf = (ROOT / "ops/aws/training/reaper.tf").read_text()
    policy = tf.split('data "aws_iam_policy_document" "reaper"', 1)[1].split("\nresource ", 1)[0]
    lists = re.findall(r"actions\s*=\s*\[([^\]]*)\]", policy)
    assert sorted({a for lst in lists for a in re.findall(r'"([^"]+)"', lst)}) == [
        "ec2:DescribeInstances",
        "ec2:TerminateInstances",
        "logs:CreateLogStream",
        "logs:PutLogEvents",
        "s3:GetObject",
        "s3:ListBucket",
        "s3:PutObject",
    ]
    assert "reserved_concurrent_executions = var.reaper_reserved_concurrency" in tf
    variables = (ROOT / "ops/aws/training/variables.tf").read_text()
    assert (
        "condition     = var.reaper_reserved_concurrency == null ? true"
        " : var.reaper_reserved_concurrency == 1" in variables
    )
    assert "dropped_after" not in tf + variables
    term = policy.split('sid       = "EndOnlyThePilotsMachines"', 1)[1].split("statement {", 1)[0]
    assert 'variable = "ec2:ResourceTag/tickr:job"' in term
    assert 'variable = "ec2:ResourceTag/tickr:owner"' in term
    assert "/dispatch/*.end" in policy and "secret" not in tf.lower()
    lst = policy.split('sid       = "TellAMissingHeartbeat"', 1)[1].split("statement {", 1)[0]
    assert 'variable = "s3:prefix"' in lst
    assert "values   = [var.reaper_heartbeat_key, var.reaper_obligation_prefix]" in lst
    put = policy.split('sid     = "EndRecordsAndHeartbeat"', 1)[1].split("statement {", 1)[0]
    assert "${var.reaper_obligation_prefix}*" in put and "s3:DeleteObject" not in policy


def test_no_lifecycle_resource_touches_the_bucket():
    tf = "".join(f.read_text() for f in (ROOT / "ops/aws/training").glob("*.tf"))
    assert "aws_s3_bucket_lifecycle_configuration" not in tf
    assert "pilot_lifecycle_rules_checked" not in tf


def test_the_lifecycle_printer_only_reads(tmp_path):
    import subprocess

    script = ROOT / "ops/aws/training/s3-lifecycle-read.sh"
    text = script.read_text()
    assert "put-bucket-lifecycle" not in text and "delete-bucket-lifecycle" not in text
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    log = tmp_path / "calls.txt"
    stub = bin_ / "aws"
    nolc = "echo 'An error occurred (NoSuchLifecycleConfiguration)' >&2; exit 254"
    rules = 'echo \'{"Rules": [{"ID": "keep"}, {"ID": "x"}]}\''
    whole = (
        'echo \'{"Rules": [{"ID": "a", "Filter": {"Prefix": ""}, "Status": "Enabled", '
        '"AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 7}}]}\''
    )
    other = (
        'echo \'{"Rules": [{"ID": "a", "Filter": {"Prefix": "l1/"}, "Status": "Enabled", '
        '"AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 1}}]}\''
    )
    denied = "echo 'An error occurred (AccessDenied) arn 123456789012' >&2; exit 254"
    cases = {
        "none": (nolc, 0, "NO LIFECYCLE CONFIGURATION"),
        "rules": (rules, 0, "HAS A LIFECYCLE CONFIGURATION (2 rule(s))"),
        "uncovered": (rules, 0, "NO ABORT RULE FOR SOME PILOT PREFIX"),
        "whole": (
            whole,
            0,
            "ABORT RULE COVERS EVERY PILOT PREFIX: l1/search/ aborted after 7 day(s)",
        ),
        "whole-models": (
            whole,
            0,
            "Models/Entry/ aborted after 7 day(s); Models/Exit/ aborted after 7 day(s); "
            "scripts/train2/ aborted after 7 day(s)",
        ),
        "partial": (other, 0, "jobs/train/ NOT COVERED"),
        "models": (
            other,
            0,
            "Models/Entry/ NOT COVERED; Models/Exit/ NOT COVERED; scripts/train2/ NOT COVERED",
        ),
        "denied": (denied, 2, "NOT READ"),
    }
    for name, (lc, rc, want) in cases.items():
        stub.write_text(
            "#!/bin/bash\n"
            f'echo "$*" >> "{log}"\n'
            'case "$1 $2" in\n'
            '  "sts get-caller-identity") echo 123456789012 ;;\n'
            f'  "s3api get-bucket-lifecycle-configuration") {lc} ;;\n'
            "  *) exit 99 ;;\n"
            "esac\n"
        )
        stub.chmod(0o755)
        r = subprocess.run(
            ["bash", str(script)],
            capture_output=True,
            text=True,
            env={"PATH": f"{bin_}:/usr/bin:/bin", "HOME": str(tmp_path)},
        )
        assert r.returncode == rc and want in r.stdout, (name, r.stdout, r.stderr)
        assert "123456789012" not in r.stdout + r.stderr
    calls = log.read_text().split("\n")
    assert {c.split(" ")[0] + " " + c.split(" ")[1] for c in calls if c} == {
        "sts get-caller-identity",
        "s3api get-bucket-lifecycle-configuration",
    }


def obligations(s3):
    return sorted(k[len(OB) :] for k in s3.objects if k.startswith(OB))


@pytest.mark.parametrize("fault", ["heartbeat-read", "heartbeat-write"])
def test_a_termination_during_a_heartbeat_fault_keeps_its_obligation(env, fault):
    ec2, s3 = FakeEC2([]), FakeS3()
    run(ec2, s3)
    ec2.instances = [inst("i-p", "running", run=RUN, token="tok", kill_at=str(NOW))]
    if fault == "heartbeat-read":
        s3.fail_get = True
    else:
        s3.fail_put.add(HB)
    with pytest.raises((ClientError, RuntimeError)):
        run(ec2, s3, NOW + 60)
    assert ec2.terminated == ["i-p"] and json.loads(s3.objects[HB])["pending"] == {}
    s3.fail_get, s3.fail_put = False, set()
    # the identity was stored in its own object although the heartbeat was not
    assert "i-p.json" in obligations(s3)
    ec2.hidden.add("i-p")  # a long gap: EC2 no longer lists it, no termination time was seen
    hb = run(ec2, s3, NOW + 7200)
    assert hb["vanished"] == ["i-p"] and list(hb["pending"]) == ["i-p"] and hb["confirmed"] == []
    assert RUN + "/dispatch/tok.end" not in s3.objects


def test_a_machine_first_seen_shutting_down_is_tracked_until_its_end(env):
    m = inst("i-s", "shutting-down", run=RUN, token="tok", kill_at=str(NOW + 999))
    ec2, s3 = FakeEC2([m]), FakeS3()
    hb = run(ec2, s3)  # a Spot or guest shutdown the reaper did not ask for
    assert list(hb["pending"]) == ["i-s"] and hb["pending"]["i-s"]["ack"] == NOW
    ec2.hidden.add("i-s")
    hb = run(ec2, s3, NOW + 7200)
    assert hb["vanished"] == ["i-s"] and list(hb["pending"]) == ["i-s"]
    ec2.hidden = set()
    m["State"]["Name"], m["StateTransitionReason"] = (
        "terminated",
        "Service (2027-01-15 08:00:40 GMT)",
    )
    hb = run(ec2, s3, NOW + 7260)
    assert hb["pending"] == {} and s3.objects[RUN + "/dispatch/tok.end"] == reaper.end_receipt(
        "i-s", RUN, "tok", NOW + 40
    )


@pytest.mark.parametrize("change", ["removed", "different"])
def test_the_receipt_is_bound_to_the_first_seen_dispatch(env, change):
    key = RUN + "/dispatch/tok.end"
    m = inst("i-t", "terminated", run=RUN, token="tok", reason="User (2027-01-15 08:00:00 GMT)")
    ec2, s3 = FakeEC2([m]), FakeS3(conflict_put={key})
    hb = run(ec2, s3)
    assert hb["pending"]["i-t"]["terminated_at"] == NOW and "i-t.term" in obligations(s3)
    if change == "removed":
        m["Tags"] = [t for t in m["Tags"] if t["Key"] != "tickr:dispatch"]
    else:
        for t in m["Tags"]:
            if t["Key"] == "tickr:dispatch":
                t["Value"] = "different"
    s3.conflict_put = set()
    hb = run(ec2, s3, NOW + 60)
    assert s3.objects[key] == reaper.end_receipt("i-t", RUN, "tok", NOW)
    assert not [k for k in s3.objects if k.endswith(".end") and k != key]
    assert hb["pending"] == {} and any("first seen 'tok'" in e for e in hb["errors"])


def test_a_receipt_is_rebuilt_from_stored_evidence_after_ec2_forgets_the_machine(env):
    key = RUN + "/dispatch/tok.end"
    m = inst("i-u", "terminated", run=RUN, token="tok", reason="User (2027-01-15 08:00:05 GMT)")
    ec2, s3 = FakeEC2([m]), FakeS3(fail_put={key})
    run(ec2, s3)
    ec2.hidden.add("i-u")
    s3.objects.pop(HB)  # even the heartbeat with its pending copy is gone
    s3.fail_put = set()
    hb = run(ec2, s3, NOW + 7200)
    assert hb["ended_unseen"] == ["i-u"] and s3.objects[key] == reaper.end_receipt(
        "i-u", RUN, "tok", NOW + 5
    )


@pytest.mark.parametrize("ka", [str(NOW * 1000), str(NOW + MAX_LIFE)])
def test_a_kill_at_beyond_launch_plus_max_life_is_no_bound(env, ka):
    ec2, s3 = FakeEC2([inst("i-v", "running", run=RUN, token="tok", kill_at=ka)]), FakeS3()
    hb = run(ec2, s3, NOW)  # launch + FALLBACK
    assert hb["unbounded"] == ["i-v"] and ec2.terminated == ["i-v"]


def test_a_kill_at_within_max_life_is_watched_until_it_passes(env):
    ka = str(NOW - 3600 + MAX_LIFE)  # launch + max_life exactly
    ec2, s3 = FakeEC2([inst("i-w", "running", run=RUN, token="tok", kill_at=ka)]), FakeS3()
    hb = run(ec2, s3, NOW)
    assert hb["watched"] == ["i-w"] and hb["unbounded"] == [] and hb["pending"] == {}
    hb = run(ec2, s3, int(ka))
    assert ec2.terminated == ["i-w"]


def test_a_later_kill_at_tag_never_extends_the_first_seen_bound(env):
    m = inst("i-x2", "running", run=RUN, token="tok", kill_at=str(NOW + 100))
    ec2, s3 = FakeEC2([m]), FakeS3()
    run(ec2, s3)
    for t in m["Tags"]:
        if t["Key"] == "tickr:kill-at":
            t["Value"] = str(NOW + 5000)
    run(ec2, s3, NOW + 100)
    assert ec2.terminated == ["i-x2"]


def test_a_machine_whose_job_tag_faded_is_still_ended_by_its_first_seen_bound(env):
    m = inst("i-y", "running", run=RUN, token="tok", kill_at=str(NOW + 100))
    ec2, s3 = FakeEC2([m]), FakeS3()
    run(ec2, s3)
    m["Tags"] = [t for t in m["Tags"] if t["Key"] not in ("tickr:job", "tickr:kill-at")]
    hb = run(ec2, s3, NOW + 100)  # read by its id only
    assert ec2.terminated == ["i-y"] and list(hb["pending"]) == ["i-y"]


def test_an_unreadable_obligation_listing_makes_the_pass_incomplete(env):
    ec2, s3 = FakeEC2([]), FakeS3()
    run(ec2, s3)
    s3.fail_list = OB
    hb = run(ec2, s3, NOW + 60)
    assert hb["complete"] is False and hb["errors"] == ["obligations: AccessDenied"]


def test_no_heartbeat_and_an_unreadable_obligation_listing_writes_nothing(env):
    # whether history exists cannot be told: no heartbeat is written
    ec2, s3 = FakeEC2([]), FakeS3(fail_list=OB)
    with pytest.raises(RuntimeError):
        run(ec2, s3)
    assert HB not in s3.objects


def test_obligations_are_read_across_listing_pages(env):
    ms = [
        inst(f"i-{n}", "running", run=RUN, token=f"t{n}", kill_at=str(NOW + 50)) for n in range(5)
    ]
    ec2, s3 = FakeEC2(ms), FakeS3()
    run(ec2, s3)
    assert len(obligations(s3)) == 5
    ec2.hidden = {m["InstanceId"] for m in ms}
    hb = run(ec2, s3, NOW + 60)
    assert sorted(hb["vanished"]) == [f"i-{n}" for n in range(5)]


def test_the_heartbeat_names_its_contract_job_and_owner(env):
    hb = run(FakeEC2([]), FakeS3())
    assert (hb["contract"], hb["job"], hb["owner"], hb["max_life"]) == (
        4,
        "train",
        "pilot",
        MAX_LIFE,
    )
    assert isinstance(hb["vanished"], list) and isinstance(hb["held"], list)


class DownS3(FakeS3):
    """A store that can be down as a whole (every call fails)."""

    down = False

    def put_object(self, **k):
        if self.down:
            raise ClientError("ServiceUnavailable")
        return super().put_object(**k)

    def get_object(self, **k):
        if self.down:
            raise ClientError("ServiceUnavailable")
        return super().get_object(**k)

    def list_objects_v2(self, **k):
        if self.down:
            raise ClientError("ServiceUnavailable")
        return super().list_objects_v2(**k)


def clean(hb):
    keys = ("pending", "errors", "failed", "vanished", "unbounded", "held")
    return bool(hb.get("complete")) and not any(hb.get(k) for k in keys)


def test_a_whole_store_outage_during_a_termination_is_a_stored_gap(env):
    ec2, s3 = FakeEC2([]), DownS3()
    run(ec2, s3)
    ec2.instances = [inst("i-p", "running", run=RUN, token="tok", kill_at="1")]
    s3.down = True
    with pytest.raises(RuntimeError):  # the heartbeat cannot be read: none is written
        run(ec2, s3, NOW + 60)
    assert ec2.terminated == ["i-p"]  # termination does not wait for the store
    s3.down = False
    ec2.hidden.add("i-p")  # unlisted before the store is back: nothing was made durable
    hb = run(ec2, s3, NOW + 7200)
    assert not clean(hb) and hb["gaps"] == [[NOW, NOW + 7200]]
    hb = run(ec2, s3, NOW + 7260)  # every later heartbeat still names the gap
    assert hb["gaps"] == [[NOW, NOW + 7200]] and f"gap-{NOW}-{NOW + 7200}.json" in obligations(s3)


def test_a_heartbeat_within_the_gap_bound_records_no_gap(env):
    ec2, s3 = FakeEC2([]), FakeS3()
    run(ec2, s3)
    hb = run(ec2, s3, NOW + GAP)
    assert hb["gaps"] == [] and hb["errors"] == []


@pytest.mark.parametrize("tag", ["tickr:owner", "tickr:job", "tickr:dispatch", "tickr:kill-at"])
def test_a_fading_tag_never_drops_a_pending_receipt(env, tag):
    key = RUN + "/dispatch/tok.end"
    m = inst(
        "i-p",
        "terminated",
        run=RUN,
        token="tok",
        kill_at="1",
        reason="User (2027-01-15 08:00:00 GMT)",
    )
    ec2, s3 = FakeEC2([m]), FakeS3(conflict_put={key})
    run(ec2, s3)
    m["Tags"] = [t for t in m["Tags"] if t["Key"] != tag]
    s3.conflict_put = set()
    hb = run(ec2, s3, NOW + 60)
    assert s3.objects[key] == reaper.end_receipt("i-p", RUN, "tok", NOW) and hb["pending"] == {}


@pytest.mark.parametrize("tag", ["tickr:owner", "tickr:job", "tickr:dispatch", "tickr:kill-at"])
def test_a_watched_machine_that_ends_with_a_faded_tag_gets_its_receipt(env, tag):
    m = inst("i-p", "running", run=RUN, token="tok", kill_at=str(NOW + 5000))
    ec2, s3 = FakeEC2([m]), FakeS3()
    assert run(ec2, s3)["watched"] == ["i-p"]
    m["State"]["Name"], m["StateTransitionReason"] = "terminated", "Spot (2027-01-15 08:00:30 GMT)"
    m["Tags"] = [t for t in m["Tags"] if t["Key"] != tag]
    run(ec2, s3, NOW + 60)
    assert s3.objects[RUN + "/dispatch/tok.end"] == reaper.end_receipt("i-p", RUN, "tok", NOW + 30)


@pytest.mark.parametrize("tag", ["tickr:owner", "tickr:job", "tickr:kill-at"])
def test_a_live_overdue_machine_with_a_faded_tag_is_still_ended(env, tag):
    m = inst("i-p", "running", run=RUN, token="tok", kill_at=str(NOW + 30))
    ec2, s3 = FakeEC2([m]), FakeS3()
    run(ec2, s3)
    m["Tags"] = [t for t in m["Tags"] if t["Key"] != tag]
    hb = run(ec2, s3, NOW + 60)
    assert ec2.terminated == ["i-p"] and list(hb["pending"]) == ["i-p"]


def test_a_never_seen_machine_without_the_owner_tag_stays_foreign(env):
    ec2, s3 = FakeEC2([inst("i-q", "running", owner=None, kill_at="1")]), FakeS3()
    hb = run(ec2, s3)
    assert hb["foreign"] == ["i-q"] and ec2.terminated == [] and obligations(s3) == []


class GapFailS3(DownS3):
    """A store whose write of a gap object fails with a given code."""

    failgap = None

    def put_object(self, **k):
        if self.failgap and "gap-" in k["Key"]:
            raise ClientError(self.failgap)
        return super().put_object(**k)


@pytest.mark.parametrize("code", ["InternalError", "ConditionalRequestConflict", "SlowDown"])
def test_a_gap_whose_object_fails_once_is_kept_and_stored_by_the_next_pass(env, code):
    ec2, s3 = FakeEC2([]), GapFailS3()
    run(ec2, s3)
    ec2.instances = [inst("i-p", "running", run=RUN, token="tok", kill_at="1")]
    s3.down = True
    with pytest.raises(RuntimeError):
        run(ec2, s3, NOW + 60)
    s3.down = False
    ec2.hidden.add("i-p")
    s3.failgap = code
    with pytest.raises(RuntimeError):  # the gap is due and not durable: no heartbeat
        run(ec2, s3, NOW + 7200)
    assert json.loads(s3.objects[HB])["time"] == NOW  # the stale heartbeat keeps the gap's start
    s3.failgap = None
    hb = run(ec2, s3, NOW + 7260)
    assert hb["gaps"] == [[NOW, NOW + 7260]] and not clean(hb)
    assert run(ec2, s3, NOW + 7320)["gaps"] == [[NOW, NOW + 7260]]


def test_a_heartbeat_without_an_integer_time_is_unreadable(env):
    ec2, s3 = FakeEC2([]), FakeS3()
    run(ec2, s3)
    d = json.loads(s3.objects[HB])
    d["time"] = str(d["time"])
    s3.objects[HB] = json.dumps(d).encode()
    with pytest.raises(RuntimeError):
        run(ec2, s3, NOW + 7200)
    assert json.loads(s3.objects[HB])["time"] == str(NOW)


def test_a_heartbeat_time_ahead_of_the_clock_cannot_hide_a_gap(env):
    ec2, s3 = FakeEC2([]), FakeS3()
    run(ec2, s3)
    d = json.loads(s3.objects[HB])
    d["time"] = NOW + 100000  # written at NOW with a body time far ahead
    s3.objects[HB], s3.lastmod = json.dumps(d).encode(), {HB: NOW}
    hb = run(ec2, s3, NOW + 7200)
    assert hb["gaps"] == [[NOW, NOW + 7200]] and not clean(hb)


def test_a_heartbeat_from_the_future_without_a_store_time_is_unreadable(env):
    ec2, s3 = FakeEC2([]), FakeS3()
    run(ec2, s3)
    d = json.loads(s3.objects[HB])
    d["time"] = NOW + 100000
    s3.objects[HB] = json.dumps(d).encode()
    with pytest.raises(RuntimeError):
        run(ec2, s3, NOW + 7200)
    assert json.loads(s3.objects[HB])["time"] == NOW + 100000


def test_a_missing_heartbeat_with_stored_obligations_is_a_gap_from_an_unknown_start(env):
    ec2, s3 = (
        FakeEC2([inst("i-p", "running", run=RUN, token="tok", kill_at=str(NOW + 9999))]),
        FakeS3(),
    )
    run(ec2, s3)
    del s3.objects[HB]
    s3.etags.pop(HB, None)
    hb = run(ec2, s3, NOW + 7200)
    assert hb["gaps"] == [[0, NOW + 7200]] and not clean(hb)


def test_a_missing_heartbeat_with_no_history_starts_clean(env):
    hb = run(FakeEC2([]), FakeS3())
    assert hb["gaps"] == [] and clean(hb)


def test_a_malformed_gap_key_makes_the_pass_incomplete(env):
    ec2, s3 = FakeEC2([]), FakeS3()
    run(ec2, s3)
    s3.objects[OB + "gap-1-2-3.json"] = b"{}"
    assert run(ec2, s3, NOW + 60)["complete"] is False


def test_the_pilot_template_exposes_its_instance_tags_to_the_boot_script():
    tf = (ROOT / "ops/aws/training/reaper.tf").read_text()
    pilot = tf.split('resource "aws_launch_template" "pilot"', 1)[1]
    meta = pilot.split("metadata_options {", 1)[1].split("}", 1)[0]
    assert 'instance_metadata_tags = "enabled"' in meta
    assert 'http_tokens            = "required"' in meta
    # EC2 refuses a launch with metadata tags on when an instance tag key holds a space or "/"
    tags = [b.split("}", 1)[0] for b in pilot.split("tags = {")[1:]]
    keys = [k for b in tags for k in re.findall(r'^\s*"?([^"=\n]+?)"?\s*=', b, re.M)]
    assert {"tickr:role", "tickr:job", "tickr:owner", "Name"} <= set(keys), keys
    assert keys and all(" " not in k and "/" not in k for k in keys), keys


# a pending observation or a failed write is no decision that the end is due
def test_a_failed_first_identity_write_does_not_end_a_machine_before_its_deadline(env):
    m = inst("i-demo", "running", run=RUN, token="tok", kill_at=str(NOW + 5000))
    ec2, s3 = FakeEC2([m]), FakeS3(fail_put={OB + "i-demo.json"})
    hb = run(ec2, s3)
    assert "i-demo" in hb["pending"] and ec2.terminated == [] and hb["watched"] == ["i-demo"]
    s3.fail_put = set()
    hb = run(ec2, s3, NOW + 600)
    assert ec2.terminated == [] and hb["watched"] == ["i-demo"] and "i-demo" not in hb["pending"]
    hb = run(ec2, s3, NOW + 5000)  # its deadline: ended at once
    assert ec2.terminated == ["i-demo"] and hb["requested"] == ["i-demo"]


def test_a_machine_missing_from_one_exact_read_is_not_ended_before_its_deadline(env):
    m = inst("i-demo", "running", run=RUN, token="tok", kill_at=str(NOW + 5000))
    ec2, s3 = FakeEC2([m]), FakeS3()
    run(ec2, s3)
    ec2.hidden = {"i-demo"}
    hb = run(ec2, s3, NOW + 60)
    assert hb["vanished"] == ["i-demo"] and ec2.terminated == []
    ec2.hidden = set()
    hb = run(ec2, s3, NOW + 120)
    assert ec2.terminated == [] and hb["watched"] == ["i-demo"]


def test_a_requested_termination_is_sent_again_while_the_machine_lives(env):
    m = inst("i-demo", "running", run=RUN, token="tok", kill_at=str(NOW))
    ec2, s3 = FakeEC2([m], fail_terminate=1), FakeS3()
    run(ec2, s3)
    assert ec2.terminated == []
    run(ec2, s3, NOW + 60)
    assert ec2.terminated == ["i-demo"]


# a gap never disappears behind a failed obligation listing
def test_a_deleted_heartbeat_with_settled_history_and_a_failed_listing_keeps_the_gap(env):
    m = inst("i-demo", "terminated", run=RUN, token="tok", reason="User (2027-01-15 08:00:30 GMT)")
    ec2, s3 = FakeEC2([m]), FakeS3()
    hb = run(ec2, s3)
    assert hb["confirmed"] == ["i-demo"]
    ec2.instances = []
    del s3.objects[HB]
    s3.fail_list = OB
    with pytest.raises(RuntimeError):
        run(ec2, s3, NOW + 700)
    assert HB not in s3.objects
    s3.fail_list = False
    hb = run(ec2, s3, NOW + 760)
    assert hb["gaps"] == [[0, NOW + 760]] and hb["complete"] is True


# an incomplete first identity is never settled as a non-dispatch machine
def test_a_first_identity_without_its_dispatch_is_held_when_a_dispatch_appears_later(env):
    m = inst("i-demo", "running", kill_at=str(NOW + 5000))  # owner and job, no run or token yet
    ec2, s3 = FakeEC2([m]), FakeS3()
    run(ec2, s3)
    m["Tags"] += [{"Key": "tickr:run", "Value": RUN}, {"Key": "tickr:dispatch", "Value": "tok"}]
    run(ec2, s3, NOW + 60)
    assert "i-demo.later" in obligations(s3)
    m["State"]["Name"], m["StateTransitionReason"] = "terminated", "User (2027-01-15 08:00:30 GMT)"
    hb = run(ec2, s3, NOW + 120)
    assert hb["held"] == ["i-demo"] and "i-demo" in hb["pending"]
    assert "i-demo.done" not in obligations(s3)
    hb = run(ec2, s3, NOW + 180)  # every later pass still holds it
    assert hb["held"] == ["i-demo"] and "i-demo.done" not in obligations(s3)


def test_a_machine_that_never_names_a_dispatch_is_still_settled(env):
    m = inst("i-demo", "running", kill_at=str(NOW + 5000))
    ec2, s3 = FakeEC2([m]), FakeS3()
    run(ec2, s3)
    m["State"]["Name"], m["StateTransitionReason"] = "terminated", "User (2027-01-15 08:00:30 GMT)"
    hb = run(ec2, s3, NOW + 60)
    assert hb["confirmed"] == ["i-demo"] and "i-demo.done" in obligations(s3)


# the role may end only machines whose CURRENT tags carry job and owner
PILOT_PROFILE = "arn:aws:iam::0:instance-profile/tickr-training-pilot"


class PolicyEC2(FakeEC2):
    """Terminate allowed only as the deployed policy (reaper.tf) allows it: the machine's current
    tickr:job and tickr:owner tags, or the pilot template's own instance profile."""

    def terminate_instances(self, InstanceIds):
        for i in self.instances:
            if i["InstanceId"] in InstanceIds:
                t = {x["Key"]: x["Value"] for x in i["Tags"]}
                by_tags = t.get("tickr:job") == "train" and t.get("tickr:owner") == "pilot"
                by_profile = i.get("IamInstanceProfile", {}).get("Arn") == PILOT_PROFILE
                if not (by_tags or by_profile):
                    raise ClientError("UnauthorizedOperation")
        return super().terminate_instances(InstanceIds)


@pytest.mark.parametrize("tag", ["tickr:owner", "tickr:job"])
def test_a_pilot_machine_whose_ownership_tag_is_removed_still_ends_at_its_kill_at(env, tag):
    m = inst("i-demo", "running", run=RUN, token="tok", kill_at=str(NOW + 60))
    m["IamInstanceProfile"] = {"Arn": PILOT_PROFILE}
    ec2, s3 = PolicyEC2([m]), FakeS3()
    run(ec2, s3)
    m["Tags"] = [t for t in m["Tags"] if t["Key"] != tag]  # really removed
    hb = run(ec2, s3, NOW + 120)
    assert ec2.terminated == ["i-demo"] and hb["held"] == []


def test_a_removed_owner_tag_without_the_pilot_profile_is_held_and_its_own_shutdown_settles_it(env):
    m = inst("i-demo", "running", run=RUN, token="tok", kill_at=str(NOW + 60))
    ec2, s3 = PolicyEC2([m]), FakeS3()
    run(ec2, s3)
    m["Tags"] = [t for t in m["Tags"] if t["Key"] != "tickr:owner"]  # really removed
    hb = run(ec2, s3, NOW + 120)
    assert ec2.terminated == [] and hb["held"] == ["i-demo"] and "i-demo" in hb["pending"]
    assert any("denied by the ownership condition" in e for e in hb["errors"])
    # the machine's own shutdown (template first line / wrapper deadline) ends it
    m["State"]["Name"], m["StateTransitionReason"] = "terminated", "User (2027-01-15 08:05:00 GMT)"
    hb = run(ec2, s3, NOW + 600)
    assert hb["confirmed"] == ["i-demo"] and f"{RUN}/dispatch/tok.end" in s3.objects


def test_a_removed_kill_at_tag_still_ends_the_machine_by_its_first_seen_bound(env):
    m = inst("i-demo", "running", run=RUN, token="tok", kill_at=str(NOW + 60))
    ec2, s3 = PolicyEC2([m]), FakeS3()
    run(ec2, s3)
    m["Tags"] = [t for t in m["Tags"] if t["Key"] != "tickr:kill-at"]
    run(ec2, s3, NOW + 120)
    assert ec2.terminated == ["i-demo"]


@pytest.mark.parametrize("left", [["tickr:owner", "tickr:kill-at"], ["tickr:kill-at"], []])
def test_a_pilot_machine_without_its_job_tag_before_the_first_pass_is_listed_by_its_profile(
    env, left
):
    m = inst("i-demo", "running", run=RUN, token="tok", kill_at=str(NOW + 60))
    m["IamInstanceProfile"] = {"Arn": PILOT_PROFILE}
    m["Tags"] = [t for t in m["Tags"] if t["Key"] in left]  # removed before any pass saw it
    ec2, s3 = PolicyEC2([m]), FakeS3()
    hb = run(ec2, s3)
    assert "i-demo" not in hb["foreign"] and "i-demo.json" in obligations(s3)
    if "tickr:kill-at" in left:
        assert ec2.terminated == [] and hb["watched"] == ["i-demo"]
        run(ec2, s3, NOW + 120)
    assert ec2.terminated == ["i-demo"]  # at its kill-at, or launch + fallback without one


def test_a_machine_of_another_profile_without_the_job_tag_is_not_listed(env):
    m = inst("i-other", "running", kill_at="1")
    m["IamInstanceProfile"] = {"Arn": "arn:aws:iam::0:instance-profile/tickr-training"}
    m["Tags"] = [t for t in m["Tags"] if t["Key"] != "tickr:job"]
    ec2, s3 = PolicyEC2([m]), FakeS3()
    hb = run(ec2, s3)
    assert ec2.terminated == [] and hb["seen"] == [] and hb["pages"] == 0


def test_one_machine_listed_by_its_tag_and_its_profile_is_judged_once(env):
    m = inst("i-demo", "running", run=RUN, token="tok", kill_at="1")
    m["IamInstanceProfile"] = {"Arn": PILOT_PROFILE}
    ec2, s3 = PolicyEC2([m]), FakeS3()
    hb = run(ec2, s3)
    assert ec2.terminated == ["i-demo"] and [x["id"] for x in hb["seen"]] == ["i-demo"]


# Two passes that overlap (no reserved concurrency, an event delivered twice, a retry): pass B runs
# whole at every write point of pass A (each S3 PUT and each termination, before and after it).


class StampS3(FakeS3):
    """FakeS3 that records the body time of every heartbeat it stores."""

    def __init__(self):
        super().__init__()
        self.hb_times, self.stored = [], []

    def put_object(self, Bucket, Key, Body, IfNoneMatch=None, IfMatch=None):
        super().put_object(Bucket, Key, Body, IfNoneMatch=IfNoneMatch, IfMatch=IfMatch)
        self.stored.append(Key)
        if Key == HB:
            self.hb_times.append(json.loads(Body)["time"])


TOK = "xs1-e1-a1-fleet-r1"
ENDED = "User initiated (2027-01-15 08:00:00 GMT)"


def overlap_world(case, warm):
    if case == "overdue":
        m = inst("i-o", "running", kill_at=str(NOW - 1), run=RUN, token=TOK)
    elif case == "ended":
        m = inst("i-o", "terminated", kill_at=str(NOW + 60), run=RUN, token=TOK, reason=ENDED)
    else:  # watched: its kill-at is still ahead
        m = inst("i-o", "running", kill_at=str(NOW + 600), run=RUN, token=TOK)
    ec2, s3 = FakeEC2([m]), StampS3()
    if warm:
        run(FakeEC2([]), s3, NOW - 60)  # an earlier heartbeat exists
    return m, ec2, s3


def calls_of_one_pass(case, warm):
    _, ec2, s3 = overlap_world(case, warm)
    n0, t0 = len(s3.puts), 0
    run(ec2, s3)
    return len(s3.puts) - n0 + len(ec2.terminated) - t0


def interleave(ec2, s3, at, after, b_now):
    """Run pass A at NOW; at its call number `at` run pass B whole (before or after that call)."""
    state = {"n": 0, "nested": False, "b": None}

    def hook(real):
        def call(*a, **kw):
            mine = not state["nested"] and state["n"] == at
            if not state["nested"]:
                state["n"] += 1
            if mine and not after:
                other()
            r = real(*a, **kw)
            if mine and after:
                other()
            return r

        return call

    def other():
        state["nested"] = True
        try:
            state["b"] = run(ec2, s3, b_now)
        except ClientError as e:
            state["b"] = e  # the later heartbeat writer loses and writes nothing
        finally:
            state["nested"] = False

    s3.put_object, ec2.terminate_instances = hook(s3.put_object), hook(ec2.terminate_instances)
    try:
        a = run(ec2, s3)
    except ClientError as e:
        a = e
    return a, state["b"]


@pytest.mark.parametrize("case", ["overdue", "ended", "watched"])
@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("b_now", [NOW, NOW + 30])  # delivered twice in one minute; a late retry
def test_two_overlapping_passes_keep_every_obligation_and_never_rewind_the_heartbeat(
    env, case, warm, b_now
):
    points = calls_of_one_pass(case, warm)
    assert points >= 2
    for at in range(points):
        for after in (False, True):
            m, ec2, s3 = overlap_world(case, warm)
            a, b = interleave(ec2, s3, at, after, b_now)
            where = f"{case} warm={warm} B at call {at} {'after' if after else 'before'}"
            assert b is not None, where  # pass B did run inside pass A
            # of the two passes at least one stored its heartbeat; a loser raised and wrote none
            assert not (isinstance(a, ClientError) and isinstance(b, ClientError)), where
            for e in (a, b):
                if isinstance(e, ClientError):
                    assert e.response["Error"]["Code"] == "PreconditionFailed", where
            assert s3.hb_times == sorted(s3.hb_times), where  # never back in time
            # one first-seen identity, whichever pass stored it, bound to the tagged dispatch
            ident = json.loads(s3.objects[OB + "i-o.json"])
            assert (ident["run"], ident["token"]) == (RUN, TOK), where
            assert ident["first_seen"] in (NOW, b_now), where
            assert s3.stored.count(OB + "i-o.json") == 1, where  # stored once, never replaced
            if case == "overdue":
                assert "i-o" in ec2.terminated, where
                assert m["State"]["Name"] == "shutting-down", where
                m["State"]["Name"], m["StateTransitionReason"] = "terminated", ENDED
            if case == "watched":
                assert ec2.terminated == [], where
            # the following clean passes settle what the overlap left
            last = run(ec2, s3, max(NOW, b_now) + 60)
            last = run(ec2, s3, max(NOW, b_now) + 120)
            assert last["errors"] == [] and last["complete"] is True, where
            assert s3.hb_times == sorted(s3.hb_times), where
            if case == "watched":
                assert last["pending"] == {} and last["watched"] == ["i-o"], where
                continue
            key = RUN + "/dispatch/" + TOK + ".end"
            assert s3.objects[key] == reaper.end_receipt("i-o", RUN, TOK, NOW - 3600 + 3600), where
            assert OB + "i-o.done" in s3.objects and last["pending"] == {}, where
            assert s3.stored.count(key) == s3.stored.count(OB + "i-o.done") == 1, where
            assert {k for k in s3.objects if k.startswith(OB + "i-o.")} <= {
                OB + "i-o.json",
                OB + "i-o.term",
                OB + "i-o.done",
                OB + "i-o.seen-end",
            }, where
            assert s3.stored.count(OB + "i-o.seen-end") <= 1, where


def test_an_event_delivered_twice_in_one_minute_is_one_more_harmless_pass(env):
    m = inst("i-o", "running", kill_at=str(NOW - 1), run=RUN, token=TOK)
    ec2, s3 = FakeEC2([m]), StampS3()
    first = run(ec2, s3)
    second = run(ec2, s3)  # the same minute again: reads the first one's heartbeat
    assert ec2.terminated == ["i-o"]  # shutting-down: not sent again
    assert s3.hb_times == [NOW, NOW] and second["gaps"] == [] and second["errors"] == []
    assert first["pending"].keys() == second["pending"].keys() == {"i-o"}


def test_throttled_minutes_leave_a_stored_gap_every_later_heartbeat_names(env):
    m = inst("i-o", "running", kill_at=str(NOW + 3600), run=RUN, token=TOK)
    ec2, s3 = FakeEC2([m]), StampS3()
    run(ec2, s3)
    # no pass ran for longer than the gap bound (throttled, or not delivered): the launcher
    # refuses a heartbeat that old (e2e start-reaper-heartbeat-stale and -old-sweep), and the
    # next pass stores the gap, which every later heartbeat lists
    hb = run(ec2, s3, NOW + GAP + 60)
    assert hb["gaps"] == [[NOW, NOW + GAP + 60]]
    assert OB + f"gap-{NOW}-{NOW + GAP + 60}.json" in s3.objects
    assert run(ec2, s3, NOW + GAP + 120)["gaps"] == [[NOW, NOW + GAP + 60]]


# The normal end of a pilot machine: it shuts itself down (the job's stop, its money cutoff, the
# watchdog). EC2 then shows "terminated" with StateTransitionReason "User initiated" and NO date
# (StateReason Client.InstanceInitiatedShutdown), so it names no termination time.


def guest_end(m):
    m["State"]["Name"] = "terminated"
    m["StateTransitionReason"] = "User initiated"
    m["StateReason"] = {
        "Code": "Client.InstanceInitiatedShutdown",
        "Message": "Client.InstanceInitiatedShutdown: Instance initiated shutdown",
    }


def receipt(s3, tok=TOK):
    return json.loads(s3.objects[RUN + "/dispatch/" + tok + ".end"])


def test_a_machine_that_shut_itself_down_gets_an_upper_bound_receipt(env):
    m = inst("i-g", "running", kill_at=str(NOW + 3600), run=RUN, token=TOK)
    ec2, s3 = FakeEC2([m]), FakeS3()
    assert run(ec2, s3)["watched"] == ["i-g"]  # seen live: its identity is stored
    guest_end(m)
    hb = run(ec2, s3, NOW + 60)  # the first pass that reads it gone
    assert receipt(s3) == {
        "basis": "terminal_observed_by",
        "instance": "i-g",
        "run": RUN,
        "terminated_at": NOW + 60 + 1,  # the read lies inside that pass: its start + PASS
        "token": TOK,
    }
    assert hb["pending"] == {} and hb["held"] == [] and hb["errors"] == []
    assert hb["confirmed"] == ["i-g"] and ec2.terminated == []
    assert json.loads(s3.objects[OB + "i-g.seen-end"])["seen_at"] == NOW + 60 + 1
    later = run(ec2, s3, NOW + 120)  # settled: nothing more
    assert later["pending"] == {} and later["errors"] == []


def test_the_first_terminated_reading_bounds_the_end_not_shutting_down(env):
    m = inst("i-g", "running", kill_at=str(NOW + 3600), run=RUN, token=TOK)
    ec2, s3 = FakeEC2([m]), FakeS3()
    run(ec2, s3)
    m["State"]["Name"], m["StateTransitionReason"] = "shutting-down", "User initiated"
    assert "i-g" in run(ec2, s3, NOW + 60)["pending"]
    guest_end(m)
    run(ec2, s3, NOW + 120)  # shutting-down is not the end: the first TERMINATED reading bounds it
    assert receipt(s3)["terminated_at"] == NOW + 120 + 1
    assert receipt(s3)["basis"] == "terminal_observed_by"


def test_a_machine_first_seen_already_gone_without_a_time_stays_held(env):
    m = inst("i-g", "running", kill_at=str(NOW + 3600), run=RUN, token=TOK)
    guest_end(m)
    ec2, s3 = FakeEC2([m]), FakeS3()
    hb = run(ec2, s3)  # never seen live: no bound from this reaper
    assert hb["held"] == ["i-g"] and "i-g" in hb["pending"]
    assert RUN + "/dispatch/" + TOK + ".end" not in s3.objects
    assert run(ec2, s3, NOW + 60)["held"] == ["i-g"]


def test_a_time_ec2_names_wins_over_the_bound_until_a_receipt_is_stored(env):
    m = inst("i-g", "running", kill_at=str(NOW + 3600), run=RUN, token=TOK)
    ec2, s3 = FakeEC2([m]), FakeS3()
    run(ec2, s3)
    m["State"]["Name"], m["StateTransitionReason"] = "shutting-down", "User initiated"
    run(ec2, s3, NOW + 60)  # bound stored, no receipt yet (not terminated)
    m["State"]["Name"] = "terminated"
    m["StateTransitionReason"] = "User initiated (2027-01-15 08:01:10 GMT)"
    run(ec2, s3, NOW + 120)
    assert receipt(s3) == json.loads(reaper.end_receipt("i-g", RUN, TOK, NOW + 70))


def test_a_stored_bound_receipt_is_never_replaced_by_a_later_named_time(env):
    m = inst("i-g", "running", kill_at=str(NOW + 3600), run=RUN, token=TOK)
    ec2, s3 = FakeEC2([m]), FakeS3()
    run(ec2, s3)
    guest_end(m)
    run(ec2, s3, NOW + 60)
    first = s3.objects[RUN + "/dispatch/" + TOK + ".end"]
    m["StateTransitionReason"] = "User initiated (2027-01-15 08:00:30 GMT)"
    hb = run(ec2, s3, NOW + 120)
    assert s3.objects[RUN + "/dispatch/" + TOK + ".end"] == first and hb["errors"] == []


@pytest.mark.parametrize("field", ["since", "ack"])
def test_a_machine_held_by_the_earlier_reaper_is_settled_from_its_stored_reading(env, field):
    # "ack" (a shutting-down reading) is no bound: that pass's own reading of it terminated is
    # the state an earlier reaper left: identity stored while live, then a pass read it terminated
    # with no time and kept it pending ("terminated without a termination time") in its heartbeat
    m = inst("i-g", "running", kill_at=str(NOW + 3600), run=RUN, token=TOK)
    ec2, s3 = FakeEC2([m]), FakeS3()
    run(ec2, s3, NOW - 300)
    guest_end(m)
    hb = json.loads(s3.objects[HB])
    hb["time"] = NOW - 60
    hb["pending"] = {
        "i-g": {
            "why": "terminated without a termination time",
            "since": NOW - 240,
            "run": RUN,
            "token": TOK,
            "kill_at": str(NOW + 3600),
            "launch": NOW - 3600,
        }
    }
    if field == "ack":
        hb["pending"]["i-g"].update(why="kill-at 1 passed", since=NOW - 900, ack=NOW - 200)
    s3.objects[HB] = (json.dumps(hb, sort_keys=True) + "\n").encode()
    out = run(ec2, s3)
    bound = NOW - 240 + PASS if field == "since" else NOW + 1
    assert receipt(s3) == json.loads(
        reaper.end_receipt("i-g", RUN, TOK, bound, "terminal_observed_by")
    )
    assert out["pending"] == {} and out["confirmed"] == ["i-g"] and out["held"] == []


def test_a_first_tracking_reason_that_is_not_a_reading_of_it_gone_is_no_bound(env):
    m = inst("i-g", "running", kill_at=str(NOW + 3600), run=RUN, token=TOK)
    ec2, s3 = FakeEC2([m]), FakeS3()
    run(ec2, s3, NOW - 300)
    guest_end(m)
    hb = json.loads(s3.objects[HB])
    hb["time"] = NOW - 60
    why = {"why": "identity not stored", "since": NOW - 900, "run": RUN, "token": TOK}
    hb["pending"] = {"i-g": why}
    s3.objects[HB] = (json.dumps(hb, sort_keys=True) + "\n").encode()
    run(ec2, s3)
    assert receipt(s3)["terminated_at"] == NOW + 1  # this pass's own reading, not since


def test_a_stored_bound_still_settles_after_ec2_forgets_the_machine(env):
    m = inst("i-g", "running", kill_at=str(NOW + 3600), run=RUN, token=TOK)
    ec2, s3 = FakeEC2([m]), FakeS3(conflict_put=(RUN + "/dispatch/" + TOK + ".end",))
    run(ec2, s3)
    guest_end(m)
    assert "i-g" in run(ec2, s3, NOW + 60)["pending"]  # bound stored; the receipt write was lost
    ec2.hidden.add("i-g")
    s3.conflict_put.clear()
    hb = run(ec2, s3, NOW + 120)
    assert receipt(s3)["terminated_at"] == NOW + 60 + 1 and hb["ended_unseen"] == ["i-g"]


def test_the_terminated_reading_is_bound_to_its_instance_and_dispatch(env):
    m = inst("i-g", "running", kill_at=str(NOW + 3600), run=RUN, token=TOK)
    ec2, s3 = FakeEC2([m]), FakeS3()
    run(ec2, s3)
    guest_end(m)
    run(ec2, s3, NOW + 60)
    assert json.loads(s3.objects[OB + "i-g.seen-end"]) == {
        "instance": "i-g",
        "run": RUN,
        "token": TOK,
        "seen_at": NOW + 61,
        "state": "terminated",
    }


def test_a_terminated_reading_naming_another_dispatch_is_no_end(env):
    m = inst("i-g", "running", kill_at=str(NOW + 3600), run=RUN, token=TOK)
    ec2, s3 = FakeEC2([m]), FakeS3()
    run(ec2, s3)
    guest_end(m)
    other = {"instance": "i-g", "run": RUN, "token": "other", "seen_at": NOW, "state": "terminated"}
    s3.objects[OB + "i-g.seen-end"] = (json.dumps(other, sort_keys=True) + "\n").encode()
    hb = run(ec2, s3, NOW + 60)
    assert RUN + "/dispatch/" + TOK + ".end" not in s3.objects and hb["held"] == ["i-g"]
    assert any("another dispatch" in e for e in hb["errors"])


def test_a_normal_end_settles_though_the_first_identity_write_failed(env):
    m = inst("i-g", "running", kill_at=str(NOW + 3600), run=RUN, token=TOK)
    ec2, s3 = FakeEC2([m]), FakeS3(fail_put=(OB + "i-g.json",))
    hb = run(ec2, s3)  # identity not durable: the heartbeat keeps it, with the state first seen
    assert hb["pending"]["i-g"]["first_state"] == "running"
    s3.fail_put.clear()
    guest_end(m)
    hb = run(ec2, s3, NOW + 60)
    assert receipt(s3)["basis"] == "terminal_observed_by" and hb["pending"] == {}
    assert json.loads(s3.objects[OB + "i-g.json"])["first_state"] == "running"


def test_a_machine_held_by_the_earlier_reaper_settles_after_ec2_unlists_it(env):
    # today's machine: the earlier reaper stored its identity live, then read it terminated with
    # no time and kept that reading (why, since) in its heartbeat; EC2 then stops listing it
    m = inst("i-g", "running", kill_at=str(NOW + 3600), run=RUN, token=TOK)
    ec2, s3 = FakeEC2([m]), FakeS3()
    run(ec2, s3, NOW - 3000)
    hb = json.loads(s3.objects[HB])
    hb["time"] = NOW - 60
    hb["held"] = ["i-g"]
    hb["pending"] = {
        "i-g": {
            "why": "terminated without a termination time",
            "since": NOW - 2400,
            "run": RUN,
            "token": TOK,
            "kill_at": str(NOW + 3600),
            "launch": NOW - 3600,
        }
    }
    s3.objects[HB] = (json.dumps(hb, sort_keys=True) + "\n").encode()
    ec2.hidden.add("i-g")
    out = run(ec2, s3)
    assert receipt(s3) == json.loads(
        reaper.end_receipt("i-g", RUN, TOK, NOW - 2400 + PASS, "terminal_observed_by")
    )
    assert out["pending"] == {} and out["vanished"] == [] and out["ended_unseen"] == ["i-g"]


def test_an_unlisted_id_without_a_kept_terminated_reading_stays_vanished(env):
    m = inst("i-g", "running", kill_at=str(NOW + 3600), run=RUN, token=TOK)
    ec2, s3 = FakeEC2([m]), FakeS3()
    run(ec2, s3, NOW - 3000)
    hb = json.loads(s3.objects[HB])
    hb["time"] = NOW - 60
    hb["pending"] = {
        "i-g": {
            "why": "seen shutting down",
            "since": NOW - 2400,
            "ack": NOW - 2400,
            "run": RUN,
            "token": TOK,
        }
    }
    s3.objects[HB] = (json.dumps(hb, sort_keys=True) + "\n").encode()
    ec2.hidden.add("i-g")
    out = run(ec2, s3)
    assert out["vanished"] == ["i-g"] and RUN + "/dispatch/" + TOK + ".end" not in s3.objects


def test_an_earlier_four_field_receipt_of_the_same_dispatch_is_adopted(env):
    m = inst("i-g", "running", kill_at=str(NOW + 3600), run=RUN, token=TOK)
    ec2, s3 = FakeEC2([m]), FakeS3()
    run(ec2, s3)
    guest_end(m)
    old = {"instance": "i-g", "run": RUN, "terminated_at": NOW + 30, "token": TOK}
    key = RUN + "/dispatch/" + TOK + ".end"
    s3.objects[key] = (json.dumps(old, sort_keys=True) + "\n").encode()
    hb = run(ec2, s3, NOW + 60)
    assert json.loads(s3.objects[key]) == old and hb["pending"] == {} and hb["errors"] == []
    assert hb["confirmed"] == ["i-g"]


def test_a_bound_kept_after_a_failed_receipt_write_keeps_its_basis_on_the_retry(env):
    # the receipt of an undated termination fails to store once: the heartbeat keeps the time
    # and its basis, and the retry writes the same upper bound with basis terminal_observed_by
    m = inst("i-g", "running", kill_at=str(NOW + 3600), run=RUN, token=TOK)
    key = RUN + "/dispatch/" + TOK + ".end"
    ec2, s3 = FakeEC2([m]), FakeS3()
    run(ec2, s3)
    guest_end(m)
    s3.fail_put = {key}
    hb = run(ec2, s3, NOW + 60)
    assert hb["pending"]["i-g"]["basis"] == "terminal_observed_by"
    s3.fail_put = set()
    hb = run(ec2, s3, NOW + 120)
    assert receipt(s3) == json.loads(
        reaper.end_receipt("i-g", RUN, TOK, NOW + 60 + 1, "terminal_observed_by")
    )
    assert hb["confirmed"] == ["i-g"] and hb["pending"] == {}


def test_a_stored_bound_receipt_is_adopted_when_the_settle_write_failed_and_ec2_names_a_time(env):
    # the fallback receipt is stored, the settle record fails once, then EC2 names a time: the
    # stored receipt of this machine and dispatch stands and the machine is settled from it
    m = inst("i-g", "running", kill_at=str(NOW + 3600), run=RUN, token=TOK)
    ec2, s3 = FakeEC2([m]), FakeS3()
    run(ec2, s3)
    guest_end(m)
    s3.fail_put = {OB + "i-g.done"}
    run(ec2, s3, NOW + 60)
    first = s3.objects[RUN + "/dispatch/" + TOK + ".end"]
    s3.fail_put = set()
    m["StateTransitionReason"] = "User initiated (2027-01-15 08:00:30 GMT)"
    hb = run(ec2, s3, NOW + 120)
    assert s3.objects[RUN + "/dispatch/" + TOK + ".end"] == first
    assert hb["confirmed"] == ["i-g"] and hb["pending"] == {} and hb["errors"] == []


def test_a_named_receipt_stored_first_is_adopted_by_the_fallback_writer(env):
    m = inst("i-g", "running", kill_at=str(NOW + 3600), run=RUN, token=TOK)
    ec2, s3 = FakeEC2([m]), FakeS3()
    run(ec2, s3)
    guest_end(m)
    key = RUN + "/dispatch/" + TOK + ".end"
    named = reaper.end_receipt("i-g", RUN, TOK, NOW + 30)  # another writer stored EC2's time
    s3.objects[key] = named
    hb = run(ec2, s3, NOW + 60)
    assert s3.objects[key] == named and hb["confirmed"] == ["i-g"] and hb["errors"] == []


@pytest.mark.parametrize(
    "body",
    [
        {"instance": "i-g", "run": RUN, "terminated_at": NOW + 30, "token": "xs1-other-r1"},
        {"basis": "guess", "instance": "i-g", "run": RUN, "terminated_at": NOW + 30, "token": TOK},
        {"instance": "i-g", "run": RUN, "terminated_at": "soon", "token": TOK},
        {"instance": "i-g", "run": RUN, "terminated_at": NOW + 864000, "token": TOK},
    ],
)
def test_a_stored_receipt_of_another_dispatch_or_shape_keeps_the_hold(env, body):
    m = inst("i-g", "running", kill_at=str(NOW + 3600), run=RUN, token=TOK)
    ec2, s3 = FakeEC2([m]), FakeS3()
    run(ec2, s3)
    guest_end(m)
    key = RUN + "/dispatch/" + TOK + ".end"
    s3.objects[key] = (json.dumps(body, sort_keys=True) + "\n").encode()
    hb = run(ec2, s3, NOW + 60)
    assert "i-g" in hb["pending"] and hb["confirmed"] == []
    assert any("exists with other bytes" in e for e in hb["errors"])


@pytest.mark.parametrize(
    "proof",
    [
        {
            "instance": "i-g",
            "run": RUN,
            "token": TOK,
            "seen_at": NOW + 30,
            "state": "shutting-down",
        },
        {"instance": "i-g", "run": RUN, "token": TOK, "seen_at": NOW + 30},
        {"instance": "i-g", "run": RUN, "token": TOK, "seen_at": NOW - 600, "state": "terminated"},
    ],
)
def test_a_malformed_stored_reading_never_settles_a_machine_ec2_no_longer_lists(env, proof):
    # a .seen-end that says shutting-down, lacks its state, or predates the first sighting is no
    # evidence of an end: the unlisted machine stays unresolved and no receipt is written
    m = inst("i-g", "running", kill_at=str(NOW + 3600), run=RUN, token=TOK)
    ec2, s3 = FakeEC2([m]), FakeS3()
    run(ec2, s3)
    s3.objects[OB + "i-g.seen-end"] = (json.dumps(proof, sort_keys=True) + "\n").encode()
    ec2.hidden = {"i-g"}
    hb = run(ec2, s3, NOW + 60)
    assert RUN + "/dispatch/" + TOK + ".end" not in s3.objects
    assert hb["confirmed"] == [] and "i-g" in hb["pending"]
    # never read terminated: reported as vanished, not as a terminated reading a later pass counts
    assert hb["vanished"] == ["i-g"] and hb["held"] == []
    assert hb["pending"]["i-g"]["why"] == "not listed, no termination seen"


def test_a_bound_kept_by_a_heartbeat_without_its_basis_is_written_as_the_first_reading(env):
    # a heartbeat of the earlier head kept the time of a failed receipt write without its basis:
    # a time with no .term that equals the stored first reading's bound came from that reading
    m = inst("i-g", "running", kill_at=str(NOW + 3600), run=RUN, token=TOK)
    key = RUN + "/dispatch/" + TOK + ".end"
    ec2, s3 = FakeEC2([m]), FakeS3()
    run(ec2, s3)
    guest_end(m)
    s3.fail_put = {key}
    run(ec2, s3, NOW + 60)
    s3.fail_put = set()
    hb = json.loads(s3.objects[HB])
    del hb["pending"]["i-g"]["basis"]
    s3.objects[HB] = (json.dumps(hb, sort_keys=True) + "\n").encode()
    assert OB + "i-g.term" not in s3.objects
    hb = run(ec2, s3, NOW + 120)
    assert receipt(s3) == json.loads(
        reaper.end_receipt("i-g", RUN, TOK, NOW + 60 + 1, "terminal_observed_by")
    )
    assert hb["confirmed"] == ["i-g"] and hb["pending"] == {}
