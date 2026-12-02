"""Which model reviews a pull request: the paths part of the choice made in claude_review.py.

A pull request that changes a path matching a pattern in the base branch's
.github/claude-review-critical.txt is reviewed by the critical-path model without a triage.
Kept apart from claude_review.py, with the standard library only, so that
test_claude_review_route.py can check it without the Claude Agent SDK installed.
"""

from __future__ import annotations

from fnmatch import fnmatchcase


def load_patterns(text: str) -> list[str]:
    """The patterns of a critical-paths file: one per line; blank lines and lines starting with
    "#" are skipped, surrounding spaces removed."""
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def critical_paths(paths: list[str], patterns: list[str]) -> list[str]:
    """The changed paths that match a pattern, in their order. Matching is case-sensitive and a
    "*" also matches "/", so "src/tickr/broker/*" covers every file below that folder."""
    return [path for path in paths if any(fnmatchcase(path, p) for p in patterns)]
