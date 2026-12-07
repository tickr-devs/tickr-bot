"""Boot script of the training machines (ops/aws/training/user-data.sh).

The job wrapper is cut out of the template, its Terraform values filled in, and run with `aws`,
`shutdown`, `sleep` and `curl` replaced by stubs that record what they were asked, so the crash
loop guard is checked without AWS. The installer lines are checked as text.
"""

import os
import re
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
USER_DATA = ROOT / "ops/aws/training/user-data.sh"
MAX_FAILURES = 3  # the value the test fills into the template's max_failures
MAX_UNREADABLE = 3  # the value the test fills into the template's max_unreadable

AWS_STUB = """#!/bin/bash
S={state}
echo "$*" >> $S/calls
case "$*" in
  "s3 cp s3://b/jobs/j/until -")
    if [ -e $S/partial ] && [ ! -e $S/partial-used ]; then
      touch $S/partial-used; printf 9; exit 1
    fi
    if [ -e $S/unreadable ]; then
      left=$(cat $S/unreadable)
      echo until-unreadable >> $S/until-reads
      [ "$left" = always ] && exit 1
      if [ "$left" -gt 0 ]; then echo $((left - 1)) > $S/unreadable; exit 1; fi
    fi
    echo {until} ;;
  "s3 cp - s3://b/jobs/j/stop-"*) cat > $S/cause ;;
  *"--key jobs/j/until")
    [ -e $S/until-gone ] && {{ echo "Not Found"; exit $(cat $S/until-gone); }}
    echo "connection reset"; exit 255 ;;
  *"--key jobs/j/done") [ -e $S/done-set ] && exit 0; echo "Not Found"; exit 254 ;;
  "s3api head-object"*) echo "Not Found"; exit 254 ;;
  "s3 cp s3://b/scripts/job.sh "*) [ -e $S/job.sh ] && cp $S/job.sh "$4" || exit 1 ;;
  "s3 cp s3://b/jobs/j/failures -") [ -e $S/failures ] && cat $S/failures || exit 1 ;;
  "s3 cp - s3://b/jobs/j/failures") cat > $S/failures ;;
  "s3 cp - s3://b/jobs/j/done") [ -e $S/done-fails ] && exit 1; cat > $S/done; touch $S/done-set ;;
  "autoscaling set-desired-capacity"*) echo stop >> $S/stopped ;;
  *) exit 1 ;;
esac
"""


def _wrapper(work):
    text = USER_DATA.read_text()
    body = text.split("<<'WRAP'\n", 1)[1].split("\nWRAP\n", 1)[0]
    values = {
        "region": "us-east-1",
        "bucket": "b",
        "job": "j",
        "group": "tickr-j",
        "job_script": "scripts/job.sh",
        "max_failures": str(MAX_FAILURES),
        "max_unreadable": str(MAX_UNREADABLE),
    }
    body = re.sub(r"\$\{(\w+)\}", lambda m: values[m.group(1)], body)
    return body.replace("/work", str(work))


# The metadata service of a machine that got a Spot interruption notice.
IMDS_SPOT = """#!/bin/sh
case "$*" in
  *instance-id*) echo i-0abc ;;
  *spot/instance-action*) echo '{"action": "terminate"}' ;;
  *api/token*) echo token ;;
  *) exit 1 ;;
esac
"""


# The metadata service of a machine without a Spot notice.
IMDS = """#!/bin/sh
case "$*" in
  *instance-id*) echo i-0abc ;;
  *api/token*) echo token ;;
  *) exit 1 ;;
esac
"""


def _run(tmp_path, failures=None, job=None, unreadable=None, curl=IMDS,
         gone=False, until=None, done=False, partial=False, done_fails=False):
    state, work, bin_ = tmp_path / "state", tmp_path / "work", tmp_path / "bin"
    for d in (state, work, bin_):
        d.mkdir()
    if failures is not None:
        (state / "failures").write_text(f"{failures}\n")
    if job is not None:
        (state / "job.sh").write_text(job)
    if partial:  # the first deadline read prints a partial "9" and fails
        (state / "partial").write_text("")
    if done_fails:  # every write of jobs/j/done fails
        (state / "done-fails").write_text("")
    if done:  # jobs/j/done exists
        (state / "done-set").write_text("")
    if gone:  # S3 answers Not Found for the deadline, with this exit code (True: 254)
        (state / "until-gone").write_text("254" if gone is True else str(gone))
    if unreadable is not None:  # deadline reads that fail: a count, or "always"
        (state / "unreadable").write_text(f"{unreadable}\n")
    stubs = {
        "aws": AWS_STUB.format(
            state=state, until=int(time.time()) + 3600 if until is None else until),
        "shutdown": f'#!/bin/sh\necho "$*" >> {state}/shutdown\n',
        "sleep": "#!/bin/sh\n",
        "curl": curl,
    }
    for name, code in stubs.items():
        (bin_ / name).write_text(code)
        (bin_ / name).chmod(0o755)
    script = tmp_path / "tickr-job"
    script.write_text(_wrapper(work))
    env = {"PATH": f"{bin_}:{os.environ['PATH']}"}  # named variables only (rule 10)
    r = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, timeout=30)

    def read(name):
        f = state / name
        return f.read_text().strip() if f.exists() else None

    return r, read


def test_job_script_that_cannot_be_fetched_counts_as_a_failure(tmp_path):
    r, read = _run(tmp_path)
    assert r.returncode == 1
    assert read("failures") == "1"
    assert read("stopped") is None  # below the limit: the group may try a fresh machine
    assert read("shutdown") == "-h now"
    assert "job script could not be fetched (failure 1 of 3)" in r.stdout


def test_fetch_failures_reach_the_limit_and_stop_the_group(tmp_path):
    r, read = _run(tmp_path, failures=MAX_FAILURES - 1)
    assert read("failures") == str(MAX_FAILURES)
    assert read("stopped") == "stop"
    assert "failure 3 of 3" in r.stdout
    assert read("cause").split(" ", 1)[1] == (
        "failure-limit job script could not be fetched (failure 3 of 3)")


def test_job_that_exits_non_zero_still_counts(tmp_path):
    r, read = _run(tmp_path, failures=1, job="exit 7\n")
    assert read("failures") == "2"
    assert read("stopped") is None
    assert "job exited 7 (failure 2 of 3)" in r.stdout


def test_job_that_finishes_is_not_counted(tmp_path):
    r, read = _run(tmp_path, job="exit 0\n")
    assert read("failures") is None
    assert read("done") is not None and read("stopped") == "stop"
    assert read("cause").split(" ", 1)[1] == "job-finished exit 0"


READS_PER_CHECK = 5  # s3_read tries a read 5 times before a check counts as unreadable
# A job that runs until the wrapper stops it (the stubbed sleep returns at once).
UNTIL_STOPPED = "while [ ! -e /work/STOP ]; do /bin/sleep 0.05; done\nexit 0\n"


def test_an_unreadable_deadline_for_fewer_checks_than_the_limit_does_not_stop(tmp_path):
    fails = (MAX_UNREADABLE - 1) * READS_PER_CHECK
    r, read = _run(tmp_path, job="exit 0\n", unreadable=fails)
    assert "deadline unreadable (2 of 3 checks in a row)" in r.stdout
    assert read("done") is not None  # the job ran and finished
    assert read("cause").split(" ", 1)[1] == "job-finished exit 0"


def test_a_deadline_unreadable_at_start_on_every_check_stops_with_its_cause(tmp_path):
    r, read = _run(tmp_path, job="exit 0\n", unreadable="always")
    assert read("done") is None and read("stopped") == "stop"
    assert read("cause").split(" ", 1)[1] == (
        "until-unreadable on 3 checks in a row (before the job started)")
    assert read("until-reads").count("until-unreadable") == MAX_UNREADABLE * READS_PER_CHECK


def test_a_deadline_that_turns_unreadable_while_running_stops_after_the_limit(tmp_path):
    work = tmp_path / "work"
    state = tmp_path / "state"
    job = UNTIL_STOPPED.replace("/work", str(work)).replace(
        "while", f"echo always > {state}/unreadable\nwhile", 1)
    r, read = _run(tmp_path, job=job)
    assert read("stopped") == "stop" and read("done") is None
    assert read("cause").split(" ", 1)[1] == "until-unreadable on 3 checks in a row"
    assert "deadline unreadable (1 of 3 checks in a row)" in r.stdout


def test_installers_are_pinned_and_checked_before_they_run():
    text = USER_DATA.read_text().split("<<'WRAP'")[0]
    lines = [x.strip() for x in text.split("\n") if x.strip() and not x.strip().startswith("#")]
    # no installer is piped into a shell, and nothing is fetched from an unpinned URL
    assert not any(re.search(r"\|\s*(ba)?sh\b", x) for x in lines)
    fetches = [i for i, x in enumerate(lines) if x.startswith("curl ") and " -o /tmp/" in x]
    assert len(fetches) == 2
    for i in fetches:
        target = lines[i].split(" -o ")[1].split()[0]
        assert "${" in lines[i]  # the version or URL comes from the installers variable
        check = lines[i + 1]
        assert check.endswith("| sha256sum -c -") and target in check and "_sha256}" in check


def test_every_boot_script_render_gets_the_pinned_installers():
    variables = (ROOT / "ops/aws/training/variables.tf").read_text()
    block = variables.split('variable "installers"', 1)[1].split("\n}\n", 1)[0]
    default = block.split("default = {", 1)[1].split("\n  }", 1)[0]
    keys = re.findall(r"^\s{4}(\w+)\s+=", default, re.M)
    assert keys == ["aws_cli_version", "aws_cli_sha256", "uv_version", "uv_wheel_url", "uv_sha256"]
    for sha in re.findall(r'_sha256\s+=\s+"([^"]*)"', block):
        assert re.fullmatch(r"[0-9a-f]{64}", sha)
    used = set(re.findall(r"\$\{(\w+)\}", USER_DATA.read_text()))
    assert set(keys) <= used
    renders = 0
    for tf in ("main.tf", "autorestart.tf", "reaper.tf"):
        for call in (ROOT / "ops/aws/training" / tf).read_text().split("templatefile(")[1:]:
            renders += 1
            args = call.split("}))", 1)[0]
            for k in keys:
                assert f"{k} = var.installers.{k}" in re.sub(r"\s+", " ", args)
    assert renders == 3


def test_a_spot_notice_is_recorded_under_the_machine_before_the_job_stops(tmp_path):
    job = UNTIL_STOPPED.replace("/work", str(tmp_path / "work"))
    r, read = _run(tmp_path, job=job, curl=IMDS_SPOT)
    assert read("stopped") is None  # the group replaces the machine and the job resumes
    assert read("cause").split(" ", 1)[1] == 'spot-notice {"action": "terminate"}'
    assert "s3 cp - s3://b/jobs/j/stop-i-0abc.txt" in read("calls")


def test_a_deleted_deadline_stops_at_once(tmp_path):
    r, read = _run(tmp_path, job="exit 0\n", unreadable="always", gone=True)
    assert read("cause").split(" ", 1)[1] == "until-passed deadline gone (before the job started)"
    assert "deadline unreadable" not in r.stdout


def test_a_passed_deadline_stops_before_the_job_starts(tmp_path):
    past = int(time.time()) - 60
    r, read = _run(tmp_path, job="exit 0\n", until=past)
    assert read("done") is None and read("stopped") == "stop"
    assert read("cause").split(" ", 1)[1] == (
        f"until-passed deadline {past} (before the job started)")


def test_a_deadline_without_digits_stops_at_once(tmp_path):
    r, read = _run(tmp_path, job="exit 0\n", until="tomorrow")
    assert read("cause").split(" ", 1)[1] == (
        "until-passed deadline garbled (before the job started)")
    assert "deadline unreadable" not in r.stdout


def test_a_done_marker_stops_before_the_job_starts(tmp_path):
    r, read = _run(tmp_path, job="exit 0\n", done=True)
    assert read("stopped") == "stop" and read("failures") is None
    assert read("cause").split(" ", 1)[1] == (
        "done-marker jobs/j/done is set (before the job started)")


def test_not_found_text_without_the_service_error_exit_code_is_not_a_404(tmp_path):
    r, read = _run(tmp_path, job="exit 0\n", unreadable="always", gone=255)
    assert read("cause").split(" ", 1)[1] == (
        "until-unreadable on 3 checks in a row (before the job started)")


def test_a_failed_partial_read_is_never_joined_to_the_next_one(tmp_path):
    r, read = _run(tmp_path, job="exit 0\n", until=1000000000, partial=True)
    assert "s3 cp s3://b/scripts/job.sh" not in read("calls")
    assert read("cause").split(" ", 1)[1] == (
        "until-passed deadline 1000000000 (before the job started)")


@pytest.mark.parametrize("raw", ["1000000000x99999", " 99999999999", "99999999999", "12 34", "-5"])
def test_a_deadline_that_is_not_one_whole_number_stops_at_once(tmp_path, raw):
    r, read = _run(tmp_path, job="exit 0\n", until=f"'{raw}'")
    assert "s3 cp s3://b/scripts/job.sh" not in read("calls")
    assert read("cause").split(" ", 1)[1] == (
        "until-passed deadline garbled (before the job started)")


def test_no_instance_id_means_no_job_and_no_made_up_name(tmp_path):
    r, read = _run(tmp_path, job="exit 0\n", curl="#!/bin/sh\nexit 1\n")
    assert r.returncode == 1 and read("shutdown") == "-h now"
    assert read("calls") is None  # nothing read or written under any name
    assert "no instance id" in r.stdout


def test_a_done_marker_that_cannot_be_written_is_recorded_as_such(tmp_path):
    r, read = _run(tmp_path, job="exit 0\n", done_fails=True)
    assert read("done") is None and read("stopped") == "stop" and read("failures") is None
    assert read("cause").split(" ", 1)[1] == (
        "job-finished-unrecorded exit 0, jobs/j/done could not be written")


def test_the_spot_watch_does_not_wait_for_a_stalled_deadline_read(tmp_path):
    state = tmp_path / "state"
    job = UNTIL_STOPPED.replace("/work", str(tmp_path / "work")).replace(
        "while", f"echo always > {state}/unreadable\nwhile", 1)
    r, read = _run(tmp_path, job=job, curl=IMDS_SPOT)
    assert read("cause").split(" ", 1)[1] == 'spot-notice {"action": "terminate"}'
    assert read("stopped") is None


def test_every_metadata_and_store_call_of_the_wrapper_is_bounded():
    body = USER_DATA.read_text().split("<<'WRAP'\n", 1)[1].split("\nWRAP\n", 1)[0]
    curls = [x for x in body.split("\n") if re.search(r"\bcurl\b", x) and "#" not in x[:4]]
    assert curls and all("--max-time" in x for x in curls)
    reads = [x for x in body.split("\n") if re.search(r"\baws s3(api)? ", x)]
    assert all("timeout " in x for x in reads if "record_stop" not in x and "set-desired" not in x)


def test_a_job_that_writes_stop_and_hangs_still_meets_the_deadline(tmp_path):
    # the job writes /work/STOP itself (a lost lease, its money cutoff) and then hangs
    work = tmp_path / "work"
    job = f"touch {work}/STOP\n/bin/sleep 12\nexit 3\n"
    t = time.time()
    r, read = _run(tmp_path, job=job, until=int(time.time()) + 3)
    assert "until-passed" in (read("cause") or "") and read("stopped") == "stop"
    assert time.time() - t < 10


@pytest.mark.parametrize("rc", [0, 3])
def test_a_job_that_wrote_stop_and_exits_is_recorded_and_the_machine_ends(tmp_path, rc):
    work = tmp_path / "work"
    r, read = _run(tmp_path, job=f"touch {work}/STOP\nexit {rc}\n")
    assert read("cause").split(" ", 1)[1] == f"job-stopped exit {rc}, the job wrote {work}/STOP"
    assert read("shutdown") == "-h now" and read("done") is None and read("failures") is None


def test_a_deadline_that_passes_while_the_job_runs_stops_it(tmp_path):
    r, read = _run(tmp_path, job="/bin/sleep 12\nexit 3\n", until=int(time.time()) + 3)
    assert "until-passed" in (read("cause") or "") and read("stopped") == "stop"


@pytest.mark.parametrize("raw", ["'123\r'", "''", "0", "'0000000001'"])
def test_odd_deadlines_stop_before_the_job(tmp_path, raw):
    r, read = _run(tmp_path, job="exit 0\n", until=raw)
    assert "s3 cp s3://b/scripts/job.sh" not in read("calls")
