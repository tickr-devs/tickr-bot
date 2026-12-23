"""Boot script of the training machines (ops/aws/training/user-data.sh).

The job wrapper is cut out of the template, its Terraform values filled in, and run with `aws`,
`shutdown`, `sleep` and `curl` replaced by stubs that record what they were asked, so the crash
loop guard is checked without AWS. The installer lines are checked as text.
"""

import hashlib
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
    [ -e $S/until-now ] && {{ cat $S/until-now; exit 0; }}
    echo {until} ;;
  "s3 cp - s3://b/jobs/j/stop-"*) cat > $S/cause ;;
  *"--key jobs/j/until")
    [ -e $S/until-gone ] && {{ echo "Not Found"; exit $(cat $S/until-gone); }}
    echo "connection reset"; exit 255 ;;
  *"--key jobs/j/done") [ -e $S/done-set ] && exit 0; echo "Not Found"; exit 254 ;;
  "s3api head-object"*) echo "Not Found"; exit 254 ;;
  "s3 cp s3://b/scripts/job"*.sh" "*)
    k=${{3#s3://b/scripts/}}; [ -e "$S/$k" ] && cp "$S/$k" "$4" || exit 1
    touch $S/fetched
    # what changes in the store while the script downloads
    [ -e $S/until-at-fetch ] && cp $S/until-at-fetch $S/until-now
    [ -e $S/done-at-fetch ] && touch $S/done-set
    true ;;
  "s3 cp s3://b/jobs/j/failures -") [ -e $S/failures ] && cat $S/failures || exit 1 ;;
  "s3 cp - s3://b/jobs/j/failures") cat > $S/failures ;;
  "s3 cp - s3://b/jobs/j/done") [ -e $S/done-fails ] && exit 1; cat > $S/done; touch $S/done-set ;;
  "autoscaling set-desired-capacity"*) echo stop >> $S/stopped ;;
  *) exit 1 ;;
esac
"""


def _wrapper(work, dispatch_boot=""):
    text = USER_DATA.read_text()
    body = text.split("<<'WRAP'\n", 1)[1].split("\nWRAP\n", 1)[0]
    values = {
        "region": "us-east-1",
        "bucket": "b",
        "job": "j",
        "group": "tickr-j",
        "job_script": "scripts/job.sh",
        "dispatch_boot": dispatch_boot,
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


OLD_RUN = "l1/search/66abbd33/run/p1"  # a run of the launcher that keeps the group's controls
NEW_RUN = "Models/Exit/66abbd33/run/p1"  # a run whose controls are its own, under <run>/ctl


def _imds_tags(dispatch, md5, run=OLD_RUN):
    """The metadata service of a pilot machine whose instance tags name its dispatch, boot MD5 and
    run (None: that tag cannot be read)."""
    lines = ["  *instance-id*) echo i-0abc ;;", "  *api/token*) echo token ;;"]
    if run is not None:
        lines.append(f"  *tags/instance/tickr:run) echo '{run}' ;;")
    if dispatch is not None:
        lines.append(f"  *tags/instance/tickr:dispatch) echo '{dispatch}' ;;")
    if md5 is not None:
        lines.append(f"  *tags/instance/tickr:boot-md5) echo '{md5}' ;;")
    return "#!/bin/sh\ncase \"$*\" in\n" + "\n".join(lines) + "\n  *) exit 1 ;;\nesac\n"


def _run(tmp_path, failures=None, job=None, unreadable=None, curl=IMDS,
         gone=False, until=None, done=False, partial=False, done_fails=False,
         scripts=None, dispatch_boot="", until_at_fetch=None, done_at_fetch=False,
         ctl="jobs/j", extra=""):
    state, work, bin_ = tmp_path / "state", tmp_path / "work", tmp_path / "bin"
    for d in (state, work, bin_):
        d.mkdir()
    if failures is not None:
        (state / "failures").write_text(f"{failures}\n")
    if job is not None:
        (state / "job.sh").write_text(job)
    for name, text in (scripts or {}).items():  # other objects under scripts/ (per-dispatch copies)
        (state / name).write_text(text)
    if until_at_fetch is not None:  # the deadline the store holds once the job script is fetched
        (state / "until-at-fetch").write_text(f"{until_at_fetch}\n")
    if done_at_fetch:  # jobs/j/done appears while the job script is fetched
        (state / "done-at-fetch").write_text("")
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
    first = extra.replace("{", "{{").replace("}", "}}")
    stubs = {
        # ctl: the key prefix whose until, done and stop records the stub store holds
        # extra: stub answers placed before every other (objects of another run)
        "aws": AWS_STUB.replace("jobs/j/", ctl + "/")
        .replace('case "$*" in\n', 'case "$*" in\n' + first, 1)
        .format(state=state, until=int(time.time()) + 3600 if until is None else until),
        "shutdown": f'#!/bin/sh\necho "$*" >> {state}/shutdown\n',
        "sleep": "#!/bin/sh\n",
        "curl": curl,
    }
    for name, code in stubs.items():
        (bin_ / name).write_text(code)
        (bin_ / name).chmod(0o755)
    script = tmp_path / "tickr-job"
    script.write_text(_wrapper(work, dispatch_boot))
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


def _spot_while_running(tmp_path, job):
    """A job that marks its start, and a metadata service whose Spot notice appears only then."""
    mark = tmp_path / "state" / "started"
    curl = IMDS_SPOT.replace(
        "*spot/instance-action*) echo", f"*spot/instance-action*) [ -e {mark} ] || exit 22; echo")
    return f"touch {mark}\n" + job, curl


def test_a_spot_notice_is_recorded_under_the_machine_before_the_job_stops(tmp_path):
    job = UNTIL_STOPPED.replace("/work", str(tmp_path / "work"))
    job, curl = _spot_while_running(tmp_path, job)
    r, read = _run(tmp_path, job=job, curl=curl)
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
    job, curl = _spot_while_running(tmp_path, job)
    r, read = _run(tmp_path, job=job, curl=curl)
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


# The job leaves this mark when it runs at all.
RAN = "touch ran\nexit 0\n"


def test_a_deadline_that_passes_while_the_script_downloads_stops_before_the_job(tmp_path):
    past = int(time.time()) - 5
    r, read = _run(tmp_path, job=RAN, until_at_fetch=past)
    assert not (tmp_path / "work/ran").exists() and read("stopped") == "stop"
    assert read("cause").split(" ", 1)[1] == (
        f"until-passed deadline {past} (before the job started)")


def test_a_done_marker_set_while_the_script_downloads_stops_before_the_job(tmp_path):
    r, read = _run(tmp_path, job=RAN, done_at_fetch=True)
    assert not (tmp_path / "work/ran").exists() and read("stopped") == "stop"
    assert read("cause").split(" ", 1)[1] == (
        "done-marker jobs/j/done is set (before the job started)")


TOKEN = "xs1-66abbd33-p1-e1-a1-fleet-r1"


def _pilot(tmp_path, own, dispatch=TOKEN, md5=None, shared="touch shared\nexit 0\n"):
    named = hashlib.md5(own.encode()).hexdigest() if md5 is None else md5
    return _run(tmp_path, job=shared, scripts={f"job-{TOKEN}.sh": own}, dispatch_boot="required",
                curl=_imds_tags(dispatch, named))


def _own_end_only(read):
    """A pilot machine ended itself only: no group capacity call, no shared failure counter."""
    return read("stopped") is None and read("failures") is None and read("shutdown") == "-h now"


def test_a_pilot_machine_runs_the_exact_script_of_its_dispatch(tmp_path):
    r, read = _pilot(tmp_path, RAN)
    assert (tmp_path / "work/ran").exists() and not (tmp_path / "work/shared").exists()
    assert f"s3 cp s3://b/scripts/job-{TOKEN}.sh" in read("calls")
    assert "s3://b/scripts/job.sh" not in read("calls")


def test_a_dispatch_script_whose_md5_differs_from_its_tag_never_runs(tmp_path):
    r, read = _pilot(tmp_path, RAN, md5="0" * 32)
    assert not (tmp_path / "work/ran").exists() and _own_end_only(read)
    cause = read("cause").split(" ", 1)[1]
    assert cause.startswith(f"boot-mismatch dispatch {TOKEN}: scripts/job-{TOKEN}.sh has md5 ")
    assert cause.endswith("the dispatch named " + "0" * 32)


@pytest.mark.parametrize("dispatch, md5", [(None, "a" * 32), (TOKEN, None)])
def test_unreadable_dispatch_tags_stop_and_never_fall_back_to_the_shared_script(
        tmp_path, dispatch, md5):
    r, read = _run(tmp_path, job="touch shared\nexit 0\n", dispatch_boot="required",
                   curl=_imds_tags(dispatch, md5))
    assert not (tmp_path / "work/shared").exists() and _own_end_only(read)
    assert read("cause").split(" ", 1)[1] == (
        "boot-mismatch no tickr:dispatch and tickr:boot-md5 tags from the metadata service")
    assert "s3 cp s3://b/scripts/" not in read("calls")


@pytest.mark.parametrize("dispatch, md5, why", [
    ("../job", "a" * 32, "the dispatch tag is not a token"),
    ("-x", "a" * 32, "the dispatch tag is not a token"),
    (TOKEN, "A" * 32, f"dispatch {TOKEN}: boot digest not lowercase hex"),
    (TOKEN, "a" * 31, f"dispatch {TOKEN}: boot digest is not 32 characters"),
])
def test_malformed_dispatch_tags_stop_before_any_fetch(tmp_path, dispatch, md5, why):
    r, read = _run(tmp_path, job=RAN, dispatch_boot="required", curl=_imds_tags(dispatch, md5))
    assert not (tmp_path / "work/ran").exists() and _own_end_only(read)
    assert read("cause").split(" ", 1)[1] == "boot-mismatch " + why
    assert "s3 cp s3://b/scripts/" not in read("calls")


def test_a_pilot_dispatch_whose_deadline_passes_during_its_download_does_not_run(tmp_path):
    past = int(time.time()) - 5
    r, read = _run(tmp_path, scripts={f"job-{TOKEN}.sh": RAN}, dispatch_boot="required",
                   curl=_imds_tags(TOKEN, hashlib.md5(RAN.encode()).hexdigest()),
                   until_at_fetch=past)
    assert not (tmp_path / "work/ran").exists() and _own_end_only(read)
    assert "until-passed" in read("cause")


def test_a_missing_dispatch_script_ends_only_its_own_machine_after_three_tries(tmp_path):
    r, read = _run(tmp_path, job="touch shared\nexit 0\n", dispatch_boot="required",
                   curl=_imds_tags(TOKEN, "a" * 32))
    assert not (tmp_path / "work/shared").exists() and _own_end_only(read)
    assert read("calls").count(f"s3 cp s3://b/scripts/job-{TOKEN}.sh") == 3
    assert read("cause").split(" ", 1)[1] == (
        f"boot-mismatch dispatch {TOKEN}: scripts/job-{TOKEN}.sh could not be fetched")


def test_a_failed_pilot_job_is_its_own_failure_never_the_groups(tmp_path):
    fail = "exit 3\n"
    r, read = _run(tmp_path, scripts={f"job-{TOKEN}.sh": fail}, dispatch_boot="required",
                   curl=_imds_tags(TOKEN, hashlib.md5(fail.encode()).hexdigest()))
    assert _own_end_only(read) and read("done") is None
    assert read("cause").split(" ", 1)[1] == "job-failed job exited 3"


def test_a_spot_notice_that_arrives_while_the_script_downloads_stops_before_the_job(tmp_path):
    # the notice is absent at the first metadata reads and present once the script is fetched
    curl = IMDS_SPOT.replace(
        '*spot/instance-action*) echo',
        f'*spot/instance-action*) [ -e {tmp_path}/state/fetched ] || exit 22; echo')
    r, read = _run(tmp_path, job=RAN, curl=curl)
    assert not (tmp_path / "work/ran").exists() and read("stopped") is None
    assert read("cause").split(" ", 1)[1] == (
        'spot-notice {"action": "terminate"} (before the job started)')
    assert read("shutdown") == "-h now"


def _new_run(tmp_path, job, run=NEW_RUN, **kw):
    """A pilot machine of a run under Models/{Entry,Exit}: the store holds its controls under
    <run>/ctl only, so any read of the group's jobs/j controls fails."""
    return _run(tmp_path, scripts={f"job-{TOKEN}.sh": job}, dispatch_boot="required",
                curl=_imds_tags(TOKEN, hashlib.md5(job.encode()).hexdigest(), run=run),
                ctl=f"{NEW_RUN}/ctl", **kw)


def test_a_run_under_models_reads_and_writes_only_its_own_controls(tmp_path):
    r, read = _new_run(tmp_path, RAN)
    assert (tmp_path / "work/ran").exists() and _own_end_only(read)
    calls = read("calls")
    assert f"s3 cp s3://b/{NEW_RUN}/ctl/until -" in calls
    assert f"--key {NEW_RUN}/ctl/done" in calls
    assert f"s3 cp - s3://b/{NEW_RUN}/ctl/done" in calls
    assert "jobs/j" not in calls  # the group's until, done and stop records are never touched
    assert read("cause").split(" ", 1)[1] == "job-finished exit 0"


def test_a_done_marker_and_deadline_of_another_run_never_stop_a_run_under_models(tmp_path):
    # the group's jobs/j holds a done marker and a passed deadline (another run ended): they are
    # not this run's, so its job runs and finishes under its own <run>/ctl
    other = ('  *"--key jobs/j/done") exit 0 ;;\n'
             '  "s3 cp s3://b/jobs/j/until -") echo 1000000000 ;;\n')
    r, read = _new_run(tmp_path, RAN, extra=other)
    assert (tmp_path / "work/ran").exists()
    assert read("cause").split(" ", 1)[1] == "job-finished exit 0"
    assert "jobs/j" not in read("calls")


def test_a_run_under_models_stops_at_its_own_done_marker(tmp_path):
    r, read = _new_run(tmp_path, RAN, done=True)
    assert not (tmp_path / "work/ran").exists() and _own_end_only(read)
    assert read("cause").split(" ", 1)[1] == (
        f"done-marker {NEW_RUN}/ctl/done is set (before the job started)")


def test_a_run_under_models_stops_at_its_own_deadline(tmp_path):
    past = int(time.time()) - 60
    r, read = _new_run(tmp_path, RAN, until=past)
    assert not (tmp_path / "work/ran").exists() and _own_end_only(read)
    assert read("cause").split(" ", 1)[1] == (
        f"until-passed deadline {past} (before the job started)")
    assert f"s3 cp - s3://b/{NEW_RUN}/ctl/stop-i-0abc.txt" in read("calls")


def test_an_unreadable_run_tag_ends_the_machine_before_any_admission(tmp_path):
    r, read = _run(tmp_path, scripts={f"job-{TOKEN}.sh": RAN}, dispatch_boot="required",
                   curl=_imds_tags(TOKEN, hashlib.md5(RAN.encode()).hexdigest(), run=None))
    assert not (tmp_path / "work/ran").exists() and _own_end_only(read)
    assert read("cause").split(" ", 1)[1] == (
        "boot-mismatch no tickr:run tag from the metadata service")
    assert "until" not in read("calls") and "s3 cp s3://b/scripts/" not in read("calls")


@pytest.mark.parametrize("run", [
    "Models/Train/66abbd33/run/p1", "Models/Exit/66abbd3/run/p1", "Models/Exit/66abbd33/run/P1",
    "Models/Exit/66abbd33/run/p1/../x", "Models/Exit/66abbd33/run/p1\nx",
    "x\nModels/Exit/66abbd33/run/p1",
    "l1/search/66abbd3/run/p1", "jobs/j",
])
def test_a_run_tag_of_another_shape_ends_the_machine_before_any_admission(tmp_path, run):
    r, read = _run(tmp_path, scripts={f"job-{TOKEN}.sh": RAN}, dispatch_boot="required",
                   curl=_imds_tags(TOKEN, hashlib.md5(RAN.encode()).hexdigest(), run=run))
    assert not (tmp_path / "work/ran").exists() and _own_end_only(read)
    assert read("cause").split(" ", 1)[1].startswith("boot-mismatch the tickr:run tag is neither")
    assert "until" not in read("calls") and "s3 cp s3://b/scripts/" not in read("calls")


def test_a_run_of_the_earlier_layout_keeps_the_group_controls(tmp_path):
    r, read = _run(tmp_path, scripts={f"job-{TOKEN}.sh": RAN}, dispatch_boot="required",
                   curl=_imds_tags(TOKEN, hashlib.md5(RAN.encode()).hexdigest(), run=OLD_RUN))
    assert (tmp_path / "work/ran").exists()
    assert "s3 cp s3://b/jobs/j/until -" in read("calls") and "/ctl/" not in read("calls")
