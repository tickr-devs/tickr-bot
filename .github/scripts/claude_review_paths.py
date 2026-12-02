"""Which file-tool calls the Claude review may make: only reads inside the review root.

Kept apart from claude_review.py, with the standard library only, so that
test_claude_review_paths.py can check it without the Claude Agent SDK installed.
"""

from __future__ import annotations

from pathlib import Path

# The path argument of each file tool; a missing one means the working directory.
PATH_ARGUMENTS = {"Read": "file_path", "Grep": "path", "Glob": "path"}


def expand_braces(pattern: str) -> list[str]:
    """Every alternative of a glob brace pattern: "{a,b}/c" gives "a/c" and "b/c" (nested too)."""
    start = pattern.find("{")
    if start < 0:
        return [pattern]
    depth = 0
    parts: list[str] = []
    part_start = start + 1
    for index in range(start, len(pattern)):
        char = pattern[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                parts.append(pattern[part_start:index])
                rest = pattern[index + 1 :]
                return [
                    expanded
                    for part in parts
                    for expanded in expand_braces(pattern[:start] + part + rest)
                ]
        elif char == "," and depth == 1:
            parts.append(pattern[part_start:index])
            part_start = index + 1
    # An unclosed brace is a literal character.
    return [pattern]


def inside(root: Path, value: object) -> bool:
    """True when `value` is a path string whose every brace alternative, with symlinks resolved,
    stays within `root`. A leading "~" is refused because some glob tools expand it."""
    if not isinstance(value, str):
        return False
    return all(
        not alternative.startswith("~") and (root / alternative).resolve().is_relative_to(root)
        for alternative in expand_braces(value)
    )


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
