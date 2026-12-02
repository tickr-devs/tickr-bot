"""Which file-tool calls the Claude review may make: only reads inside the review root.

Kept apart from claude_review.py, with the standard library only, so that
test_claude_review_paths.py can check it without the Claude Agent SDK installed.
"""

from __future__ import annotations

from pathlib import Path

# The path argument of each file tool; a missing one means the working directory.
PATH_ARGUMENTS = {"Read": "file_path", "Grep": "path", "Glob": "path"}


def inside(root: Path, value: object) -> bool:
    """True when `value` is a path string that, with symlinks resolved, stays within `root`."""
    if not isinstance(value, str):
        return False
    return (root / value).resolve().is_relative_to(root)


def refusal(name: str, arguments: dict[str, object], root: Path) -> str | None:
    """None when the call may run; otherwise why it is refused."""
    if name not in PATH_ARGUMENTS:
        return f"{name} is not available in this review"
    paths = [arguments.get(PATH_ARGUMENTS[name], ".")]
    if name == "Glob":
        paths.append(arguments.get("pattern"))
    if name == "Grep" and "glob" in arguments:
        paths.append(arguments["glob"])
    if all(inside(root, path) for path in paths):
        return None
    return "only files inside the review root can be read"
