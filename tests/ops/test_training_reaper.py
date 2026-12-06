"""Cloud-side reaper of tagged training machines (ops/aws/training/reaper/reaper.py).

Run offline against in-memory EC2 and S3 stand-ins: it terminates only the job's machines past
their tickr:kill-at, never one without a valid kill-at (reported instead), records EC2's
termination time of an ended dispatch create-only, and always writes its heartbeat.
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


class ClientError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class FakeEC2:
    def __init__(self, instances, fail_terminate=False):
        self.instances, self.terminated, self.fail_terminate = instances, [], fail_terminate

    def get_paginator(self, name):
        assert name == "describe_instances"
        ec2 = self

        class P:
            def paginate(self, Filters):
                assert Filters == [{"Name": "tag:tickr:job", "Values": ["train"]}]
                yield {
                    "Reservations": [
                        {
                            "Instances": [
                                i
                                for i in ec2.instances
                                if {"Key": "tickr:job", "Value": "train"} in i.get("Tags", [])
                            ]
                        }
                    ]
                }

        return P()

    def terminate_instances(self, InstanceIds):
        if self.fail_terminate:
            raise ClientError("UnauthorizedOperation")
        self.terminated.extend(InstanceIds)


class FakeS3:
    def __init__(self):
        self.objects, self.puts = {}, []

    def put_object(self, Bucket, Key, Body, IfNoneMatch=None):
        assert Bucket == "b"
        self.puts.append(Key)
        if IfNoneMatch == "*" and Key in self.objects:
            raise ClientError("PreconditionFailed")
        self.objects[Key] = Body


def inst(iid, state, job="train", kill_at=None, run=None, token=None, reason=""):
    tags = [{"Key": "tickr:job", "Value": job}]
    for k, v in (("tickr:kill-at", kill_at), ("tickr:run", run), ("tickr:dispatch", token)):
        if v is not None:
            tags.append({"Key": k, "Value": v})
    return {
        "InstanceId": iid,
        "State": {"Name": state},
        "Tags": tags,
        "StateTransitionReason": reason,
    }


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("REAPER_BUCKET", "b")
    monkeypatch.setenv("REAPER_JOB", "train")
    monkeypatch.setenv("REAPER_HEARTBEAT_KEY", "jobs/train/reaper-heartbeat")


def run(ec2, s3):
    return reaper.handler({}, None, ec2=ec2, s3=s3, now=NOW)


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
    assert ec2.terminated == ["i-old", "i-boot"] and hb["terminated"] == ["i-old", "i-boot"]


def test_a_missing_or_unparseable_kill_at_is_reported_never_terminated(env):
    ec2, s3 = (
        FakeEC2(
            [
                inst("i-none", "running"),
                inst("i-bad", "running", kill_at="soon"),
                inst("i-neg", "running", kill_at="-5"),
                inst("i-sup", "running", kill_at="\u00b2"),
                inst("i-wide", "running", kill_at="\uff11\uff12"),
            ]
        ),
        FakeS3(),
    )
    hb = run(ec2, s3)
    assert ec2.terminated == [] and hb["unbounded"] == [
        "i-none",
        "i-bad",
        "i-neg",
        "i-sup",
        "i-wide",
    ]
    assert json.loads(s3.objects["jobs/train/reaper-heartbeat"])["unbounded"] == [
        "i-none",
        "i-bad",
        "i-neg",
        "i-sup",
        "i-wide",
    ]


def test_another_jobs_machine_is_not_seen():
    ec2 = FakeEC2([inst("i-labels", "running", job="labels", kill_at="1")])
    assert reaper.sweep(ec2, FakeS3(), "b", "train", NOW)["seen"] == []


def test_an_ended_dispatch_gets_its_end_record_once_with_ec2s_time(env):
    t = "User initiated (2027-01-15 08:00:00 GMT)"
    ec2, s3 = (
        FakeEC2(
            [inst("i-a", "terminated", kill_at="1", run=RUN, token="xs1-e1-a1-fleet-r1", reason=t)]
        ),
        FakeS3(),
    )
    hb = run(ec2, s3)
    key = RUN + "/dispatch/xs1-e1-a1-fleet-r1.end"
    assert (
        hb["ends_written"] == [key] and s3.objects[key] == b"1800000000\n"
    )  # 2027-01-15 08:00:00 UTC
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
        ]
    )
    s3 = FakeS3()
    hb = run(ec2, s3)
    assert hb["ends_written"] == [] and list(s3.objects) == ["jobs/train/reaper-heartbeat"]


def test_a_failed_terminate_is_reported_and_the_heartbeat_still_written(env):
    ec2, s3 = FakeEC2([inst("i-x", "running", kill_at="1")], fail_terminate=True), FakeS3()
    hb = run(ec2, s3)
    assert (
        hb["terminated"] == []
        and hb["errors"] == ["terminate i-x: ClientError"]
        and "jobs/train/reaper-heartbeat" in s3.objects
    )


def test_the_termination_time_parser():
    assert reaper.termination_time("User initiated (1970-01-01 00:01:40 GMT)") == 100
    assert reaper.termination_time("Server.SpotInstanceTermination") is None
    assert reaper.termination_time("") is None


def test_the_iam_policy_limits_the_reaper():
    tf = (ROOT / "ops/aws/training/reaper.tf").read_text()
    policy = tf.split('data "aws_iam_policy_document" "reaper"', 1)[1].split("\nresource ", 1)[0]
    assert sorted(set(re.findall(r'"((?:ec2|s3|logs):\w+)"', policy))) == [
        "ec2:DescribeInstances",
        "ec2:TerminateInstances",
        "logs:CreateLogStream",
        "logs:PutLogEvents",
        "s3:PutObject",
    ]
    assert 'variable = "ec2:ResourceTag/tickr:job"' in policy
    assert "/dispatch/*.end" in policy and "secret" not in tf.lower()
