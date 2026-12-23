"""The critical-paths file of the reviewer: known files of each section still match a pattern.

The reviewer in tickr-infra reads `.github/claude-review-critical.txt` from this repository's base
branch and sends a change that matches it to the critical model. Its CI cannot see this file, so
this test does: a typo or a dropped line would otherwise leave that code to the triage alone.
The rule restated here is the reviewer's: one pattern per line, blank lines and lines starting
with "#" skipped, surrounding spaces removed, case-sensitive `fnmatchcase` ("*" also matches "/").
"""

from __future__ import annotations

from fnmatch import fnmatchcase
from pathlib import Path

CRITICAL_FILE = Path(__file__).resolve().parents[1] / ".github" / "claude-review-critical.txt"


def patterns() -> list[str]:
    lines = (line.strip() for line in CRITICAL_FILE.read_text("utf-8").splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def critical(path: str) -> bool:
    return any(fnmatchcase(path, pattern) for pattern in patterns())


def test_known_critical_files_match() -> None:
    known = [
        "src/tickr/broker/webull/adapter.py",
        "src/tickr/store.py",
        "src/tickr/config.py",
        "config/bot.toml",
        "src/tickr/auth/__init__.py",
        "Dockerfile",
        "tests/test_config.py",
        "ops/systemd/tickr-bot.service.template",
        "ops/docker/entrypoint.sh",
        "ops/auth/compose.yaml",
        "ops/keys/compose.yaml",
        "tests/test_invariants.py",
        "tests/risk/test_new.py",
        "tests/test_store.py",
        "tests/baseline.py",
        "tests/conftest.py",
        ".github/claude-review-critical.txt",
        ".github/claude-review.md",
        ".github/workflows/claude-review.yml",
    ]
    assert [path for path in known if not critical(path)] == []


def test_ordinary_files_do_not_match() -> None:
    ordinary = [
        "docs/backlog.md",
        "README.md",
        "CLAUDE.md",
        "pyproject.toml",
        "uv.lock",
        "ops/aws/training/main.tf",
        "tests/ops/test_tickrun.py",
        "tests/test_no_env_dumps.py",
        ".github/workflows/ci.yml",
        "tests/test_claude_review_critical.py",
    ]
    assert [path for path in ordinary if critical(path)] == []
