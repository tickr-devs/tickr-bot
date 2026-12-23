"""GitHub job names say what they check.

A job's id is the name of its check on a pull request and in main's required checks, where it
stands alone, without its workflow's name. So every job id in .github/workflows names its
platform or subject and what it does (`python-tests`, `ios-build-and-test`, `swift-lint`), never
a bare `test`, `build`, `check` or `lint`, and no two workflows share one: a required check named
`build` would be satisfied by any job called `build`.
"""

import re
import subprocess
import textwrap
from pathlib import Path

import pytest

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
# A job id: a key directly under the top-level `jobs:` (the workflows are indented by two spaces).
JOB = re.compile(r"^  ([A-Za-z0-9_-]+):\s*$")
NAME = re.compile(r"^    name:")
SEPARATOR = "-"


def jobs_of(text: str) -> tuple[list[str], list[str]]:
    """The job ids of a workflow file, and the jobs that set a display name of their own."""
    ids: list[str] = []
    renamed: list[str] = []
    inside = False
    for line in text.splitlines():
        if line and not line[0].isspace() and not line.startswith("#"):
            inside = line.rstrip() == "jobs:"
        elif inside and (found := JOB.match(line)):
            ids.append(found.group(1))
        elif inside and ids and NAME.match(line):
            renamed.append(ids[-1])
    return ids, renamed


def test_every_job_id_says_what_it_checks_and_is_used_once():
    problems: list[str] = []
    seen: dict[str, str] = {}
    files = sorted(WORKFLOWS.glob("*.yml"))
    assert files
    for path in files:
        ids, renamed = jobs_of(path.read_text("utf-8"))
        assert ids, f"{path.name}: no jobs found"
        for job in ids:
            if job in seen:
                problems.append(f"{path.name}: job `{job}` is also in {seen[job]}")
            seen[job] = path.name
            if SEPARATOR not in job:
                problems.append(
                    f"{path.name}: job `{job}` does not say what it checks (name the platform "
                    "or subject and the action, like `ios-build-and-test`)")
        # The check is shown under `name:` when a job has one, so the id would no longer be it.
        problems += [f"{path.name}: job `{job}` sets `name:`; the id is its name"
                     for job in renamed]
    assert not problems, "\n".join(problems)


def test_the_job_reader_finds_ids_and_display_names():
    text = ("on:\n  push:\njobs:\n  a-b:\n    runs-on: x\n"
            "  c:\n    name: Other\n    steps:\n      - name: s\n")
    assert jobs_of(text) == (["a-b", "c"], ["c"])


def test_a_workflow_that_runs_pytest_installs_it():
    # 2026-11-18: record-demo ran `uv run --no-sync pytest` after a plain `uv sync --frozen`, so
    # the nightly recording failed with "Failed to spawn: pytest". pytest comes with the dev extra.
    problems = [path.name for path in sorted(WORKFLOWS.glob("*.yml"))
                if "uv run --no-sync pytest" in (text := path.read_text(encoding="utf-8"))
                and "--extra dev" not in text]
    assert not problems, problems


def test_only_the_review_holds_the_merge_app():
    # claude-review approves and queues with the tickr-merge App, and GitHub refuses an approval
    # from a pull request's own author, so a pull request any other workflow opened with that App
    # could never get its required approval. Only claude-review.yml may name the App's key or id.
    holders = [path.name for path in sorted(WORKFLOWS.glob("*.yml"))
               if re.search(r"TICKR_MERGE_APP_(KEY|ID)", path.read_text(encoding="utf-8"))]
    assert holders == ["claude-review.yml"], holders


def _ci_job(job: str) -> str:
    """The text of one job of ci.yml, from its id to the next job's."""
    text = (WORKFLOWS / "ci.yml").read_text("utf-8")
    return re.search(rf"^  {job}:\n(?:(?:    .*)?\n)+", text, re.M).group()


def test_the_halves_of_the_suite_leave_no_test_folder_out():
    job = _ci_job("python-suite")
    halves = dict(re.findall(r"^      (\w+): (tests.*)$", job, re.M))
    # Both halves run, each with its own folders.
    assert re.findall(r"^        part: \[(.+)\]$", job, re.M) == [", ".join(halves)]
    assert list(halves) == ["long", "others"]
    assert re.search(r"^      - run: uv run --no-sync pytest .*\$\{\{ env\[matrix\.part\] \}\}$",
                     job, re.M)
    root, *ignored = halves["others"].split()
    assert root == "tests"
    # tests/auth runs in its own environment, in the last step of the second half.
    long = halves["long"].split()
    assert {f"--ignore={folder}" for folder in [*long, "tests/auth"]} == set(ignored)
    assert "--confcutdir=tests/auth tests/auth" in job
    assert all((WORKFLOWS.parents[1] / folder).is_dir() for folder in long)


@pytest.mark.parametrize("changes, repo_checks, suite, python, green", [
    ("success", "success", "success", "true", True),
    ("success", "success", "skipped", "false", True),
    ("success", "success", "skipped", "true", False),
    ("success", "success", "failure", "true", False),
    ("success", "success", "cancelled", "true", False),
    ("success", "success", "failure", "false", False),
    ("success", "success", "cancelled", "false", False),
    ("failure", "success", "skipped", "", False),
    ("success", "failure", "success", "true", False),
])
def test_the_required_check_is_green_only_when_all_it_needs_is(
        changes, repo_checks, suite, python, green):
    block = _ci_job("python-tests").partition("        run: |\n")[2]
    assert block
    given = {"CHANGES": changes, "REPO_CHECKS": repo_checks, "SUITE": suite, "PYTHON": python}
    # As GitHub runs a `run:` block: bash stops at the first command that fails.
    ended = subprocess.run(["bash", "-e", "-c", textwrap.dedent(block)], env=given,
                           capture_output=True, text=True)
    assert (ended.returncode == 0) is green, ended.stdout + ended.stderr
