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
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("reaper", ROOT / "ops/aws/training/reaper/reaper.py")
reaper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reaper)

NOW = 1_800_000_000
RUN = "l1/search/45dc0627/run/search-plan-xs1-p1"
HB = "jobs/train/reaper-heartbeat"
FALLBACK = 3600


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
                assert Filters == [{"Name": "tag:tickr:job", "Values": ["train"]}]
                mine = [
                    i
                    for i in ec2.instances
                    if {"Key": "tickr:job", "Value": "train"} in i.get("Tags", [])
                    and i["InstanceId"] not in ec2.hidden
                ]
                for n, i in enumerate(mine):  # one instance a page
                    if ec2.fail_page == n:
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
    def __init__(self, fail_get=False, fail_list=False, fail_put=()):
        self.objects, self.puts, self.fail_get = {}, [], fail_get
        self.fail_list, self.fail_put = fail_list, set(fail_put)

    def put_object(self, Bucket, Key, Body, IfNoneMatch=None):
        assert Bucket == "b"
        self.puts.append(Key)
        if Key in self.fail_put:
            raise ClientError("InternalError")
        if IfNoneMatch == "*" and Key in self.objects:
            raise ClientError("PreconditionFailed")
        self.objects[Key] = Body

    def list_objects_v2(self, Bucket, Prefix, MaxKeys):
        assert Bucket == "b"
        if self.fail_list:
            raise ClientError("AccessDenied")
        ks = sorted(k for k in self.objects if k.startswith(Prefix))[:MaxKeys]
        return {"Contents": [{"Key": k} for k in ks]} if ks else {"KeyCount": 0}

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

        return {"Body": B()}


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
    monkeypatch.setenv("REAPER_HEARTBEAT_KEY", HB)
    monkeypatch.setenv("REAPER_FALLBACK_SECONDS", str(FALLBACK))
    monkeypatch.setenv("REAPER_DROPPED_AFTER", str(FALLBACK))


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
        "instance": "i-old",
        "run": RUN,
        "terminated_at": NOW + 60,
        "token": "t1",
    }


def test_a_failed_termination_keeps_the_liability_open_and_is_sent_again(env):
    ec2, s3 = FakeEC2([inst("i-x", "running", kill_at="1")], fail_terminate=2), FakeS3()
    hb = run(ec2, s3)
    assert hb["failed"] == ["i-x"] and "i-x" in hb["pending"] and ec2.terminated == []
    assert hb["errors"] == ["terminate i-x: UnauthorizedOperation"] and HB in s3.objects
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


def test_a_pending_id_the_reaper_never_saw_terminated_after_a_long_outage(env):
    tok = "xs1-e1-a1-fleet-r1"
    a = inst("i-a", "running", kill_at=str(NOW), run=RUN, token=tok)
    ec2, s3 = FakeEC2([a]), FakeS3()
    hb = run(ec2, s3)  # terminate accepted: EC2 answers shutting-down for this exact id
    assert hb["pending"]["i-a"]["ack"] == NOW
    ec2.hidden = {"i-a"}  # the reaper is down for hours; EC2 drops the ended instance
    hb = run(ec2, s3, NOW + 4 * 3600)
    key = RUN + "/dispatch/" + tok + ".end"
    assert hb["pending"] == {} and hb["confirmed"] == ["i-a"] and hb["ended_unseen"] == ["i-a"]
    assert s3.objects[key] == reaper.end_receipt("i-a", RUN, tok, NOW)  # never later than ack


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


def test_an_id_closed_by_the_outage_rule_stays_pending_until_its_receipt_is_stored(env):
    tok = "xs1-e1-a1-fleet-r4"
    key = RUN + "/dispatch/" + tok + ".end"
    ec2 = FakeEC2([inst("i-d", "running", kill_at=str(NOW), run=RUN, token=tok)])
    s3 = FakeS3(fail_put={key})
    run(ec2, s3)
    ec2.hidden = {"i-d"}
    hb = run(ec2, s3, NOW + 2 * 3600)
    assert list(hb["pending"]) == ["i-d"] and hb["confirmed"] == [] and key not in s3.objects
    s3.fail_put = set()
    hb = run(ec2, s3, NOW + 2 * 3600 + 60)
    assert hb["pending"] == {} and hb["ended_unseen"] == ["i-d"] and key in s3.objects


def test_a_non_integer_acknowledgement_is_no_evidence(env):
    ec2, s3 = FakeEC2([]), FakeS3()
    p = {"run": RUN, "token": "xs1-e1-a1-fleet-r5", "why": "x", "since": NOW, "ack": True}
    s3.objects[HB] = json.dumps({"pending": {"i-e": p}}).encode()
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
    hb2 = run(ec2, s3)
    assert hb2["ends_written"] == [] and hb2["errors"] == [] and s3.puts.count(key) == 2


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
    assert hb["ends_written"] == [] and list(s3.objects) == [HB]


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
    term = policy.split('sid       = "EndOnlyThePilotsMachines"', 1)[1].split("statement {", 1)[0]
    assert 'variable = "ec2:ResourceTag/tickr:job"' in term
    assert 'variable = "ec2:ResourceTag/tickr:owner"' in term
    assert "/dispatch/*.end" in policy and "secret" not in tf.lower()
    lst = policy.split('sid       = "TellAMissingHeartbeat"', 1)[1].split("statement {", 1)[0]
    assert 'variable = "s3:prefix"' in lst and "values   = [var.reaper_heartbeat_key]" in lst
