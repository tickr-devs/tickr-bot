"""Which file-tool calls the Claude review may make: only reads inside the review root.

Kept apart from claude_review.py, with the standard library only, so that
test_claude_review_paths.py can check it without the Claude Agent SDK installed.
"""

from __future__ import annotations

from pathlib import Path

# The path argument of each file tool. A search without one runs in the working directory; a
# Read without one is refused.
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
    try:
        return all(
            not alternative.startswith("~")
            and (root / alternative).resolve().is_relative_to(root)
            for alternative in expand_braces(value)
        )
    except (OSError, ValueError, RuntimeError):
        # A path that cannot be resolved (a NUL byte, a lone surrogate, a symlink loop) is
        # refused, never raised: the hook must decide, not fail.
        return False


def refusal(name: str, arguments: dict[str, object], root: Path) -> str | None:
    """None when the call may run; otherwise why it is refused."""
    if name not in PATH_ARGUMENTS:
        return f"{name} is not available in this review"
    paths = [arguments.get(PATH_ARGUMENTS[name], None if name == "Read" else ".")]
    if name == "Read" and paths[0] in ("", None):
        return "Read needs a file path"
    if name == "Glob":
        paths.append(arguments.get("pattern"))
    if name == "Grep" and "glob" in arguments:
        paths.append(arguments["glob"])
    if all(inside(root, path) for path in paths):
        return None
    return "only files inside the review root can be read"


def pre_tool_use(
    name: str, arguments: dict[str, object], root: Path, extras: frozenset[str]
) -> dict:
    """The PreToolUse hook's answer: a deny for a refused call, otherwise no decision, so the
    CLI's own rules and the permission callback still apply. `extras` are the non-file tools
    that may run (the comment recorder and the CLI's structured-output tool)."""
    if name in extras:
        return {}
    reason = refusal(name, arguments, root)
    if reason is None:
        return {}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }
