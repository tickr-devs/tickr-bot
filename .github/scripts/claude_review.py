"""Claude's review of one pull request head, run by .github/workflows/claude-review.yml.

Runs with the review root as its working directory: `head/` holds the pull request's head
commit (data only, never executed) and REVIEW_DIR the description, diff and trusted earlier
comments written by the workflow's previous step. This script and the instructions file
(REVIEW_INSTRUCTIONS) come from the base branch, so a pull request cannot change its own
reviewer. Claude runs through the Claude Agent SDK with Read, Grep and Glob, plus one tool that
records a comment on a changed line. Every tool call passes the PreToolUse hook `guard_tool`,
which denies anything but those tools and any path outside the review root; `allow_tool` repeats
the check for calls the CLI would ask about. The workflow removes every symlink under head/
before this runs, so a search that starts inside the root cannot walk out of it. Claude has no
shell, no network tools and no GitHub token; the OIDC request credentials are removed from the
environment before Claude starts.

The result, written to REVIEW_DIR/result.json, is the verdict ("approve" or "changes"),
a summary, the line comments, the ids of earlier comments the head fixes ("resolved") and the
run's cost; the workflow posts it.

The Claude API is reached through workload identity federation: the job's GitHub OIDC token,
kept fresh in a file because it expires after five minutes, is exchanged by the SDK for a
short-lived Claude API token. Only named variables are read from the environment.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from claude_agent_sdk import (
    ClaudeAgentOptions,
    HookContext,
    HookMatcher,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    ToolPermissionContext,
    create_sdk_mcp_server,
    query,
    tool,
)
from claude_review_paths import pre_tool_use, refusal

# The model that reviews.
MODEL = "claude-fable-5-2"
# Upper bound on model turns in one review (each tool call is a turn).
MAX_TURNS = 80
# Hard cap on the cost of one review, in US dollars; the SDK stops the run when it is reached.
MAX_BUDGET_USD = 10.0
# Seconds between OIDC token refreshes; GitHub's tokens expire after 300 seconds.
TOKEN_REFRESH_SECONDS = 240
# The audience the Claude API federation rule expects on the OIDC token.
AUDIENCE = "https://api.anthropic.com"

VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["approve", "changes"]},
        "summary": {"type": "string"},
        # Ids of this workflow's earlier line comments that the head now fixes.
        "resolved": {"type": "array", "items": {"type": "integer"}},
    },
    "required": ["verdict", "summary", "resolved"],
    "additionalProperties": False,
}

comments: list[dict[str, object]] = []


@tool(
    "comment_on_line",
    "Record one review comment on a line that the pull request adds or changes. path is "
    "relative to the repository root; line is the line number in the new version of the file.",
    {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "line": {"type": "integer", "minimum": 1},
            "body": {"type": "string"},
        },
        "required": ["path", "line", "body"],
        "additionalProperties": False,
    },
)
async def comment_on_line(args: dict[str, object]) -> dict[str, object]:
    comments.append({"path": args["path"], "line": args["line"], "body": args["body"]})
    return {"content": [{"type": "text", "text": f"Recorded comment {len(comments)}."}]}


# The review root (the working directory); the only place Claude may read.
REVIEW_ROOT = Path.cwd().resolve()


# The tool that records a comment in this process.
COMMENT_TOOL = "mcp__review__comment_on_line"
# The non-file tools the hook lets through: the comment recorder, and the tool through which the
# CLI returns the verdict when output_format is set.
EXTRA_TOOLS = frozenset({COMMENT_TOOL, "StructuredOutput"})


async def guard_tool(
    hook_input: dict[str, Any], tool_use_id: str | None, context: HookContext
) -> dict[str, Any]:
    """Runs before every tool call. Denies a refused call; never allows, so that the CLI's own
    rules and `allow_tool` still apply to the calls it lets through."""
    return pre_tool_use(
        hook_input["tool_name"], hook_input["tool_input"], REVIEW_ROOT, EXTRA_TOOLS
    )


async def allow_tool(
    name: str, arguments: dict[str, object], context: ToolPermissionContext
) -> PermissionResultAllow | PermissionResultDeny:
    """Allows the extra tools, and the file tools only inside the review root (see
    claude_review_paths)."""
    if name in EXTRA_TOOLS:
        return PermissionResultAllow()
    reason = refusal(name, arguments, REVIEW_ROOT)
    return PermissionResultAllow() if reason is None else PermissionResultDeny(message=reason)


def fetch_oidc_token(request_url: str, request_token: str) -> str:
    url = f"{request_url}&audience={urllib.parse.quote(AUDIENCE, safe='')}"
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {request_token}"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)["value"]


def write_token(path: Path, token: str) -> None:
    """Replaces the token file in one step, so the SDK never reads a partly written token."""
    partial = path.with_name(path.name + ".partial")
    partial.write_text(token)
    partial.chmod(0o600)
    os.replace(partial, path)


async def keep_token_fresh(path: Path, request_url: str, request_token: str) -> None:
    while True:
        await asyncio.sleep(TOKEN_REFRESH_SECONDS)
        try:
            token = await asyncio.to_thread(fetch_oidc_token, request_url, request_token)
        except Exception as error:  # noqa: BLE001 - any failure is logged and retried
            # The previous token stays valid until it expires; the next cycle tries again, and
            # this line names the cause if the review later fails to authenticate.
            print(f"OIDC token refresh failed, retrying: {error}", file=sys.stderr)
            continue
        write_token(path, token)


async def review(review_dir: Path, instructions: str) -> dict[str, object]:
    prompt = (
        f"Repository: {os.environ['GH_REPO']}\n"
        f"Pull request: #{os.environ['PR']}\n"
        f"Head commit: {os.environ['HEAD_SHA']}\n\n"
        f"The description is in {review_dir}/pr.json, the diff in {review_dir}/diff.patch and "
        f"earlier comments by trusted accounts in {review_dir}/comments.json. The head commit "
        "is checked out in head/; paths in the diff and in your line comments are relative to "
        "head/ (write them without the head/ prefix). Files outside the current directory "
        "cannot be read.\n\n" + instructions
    )
    options = ClaudeAgentOptions(
        model=MODEL,
        max_turns=MAX_TURNS,
        max_budget_usd=MAX_BUDGET_USD,
        tools=["Read", "Grep", "Glob"],
        allowed_tools=[COMMENT_TOOL],
        can_use_tool=allow_tool,
        # "block": a hook that fails blocks the call instead of counting as no decision.
        hooks={
            "PreToolUse": [HookMatcher(matcher=None, hooks=[guard_tool], on_failure="block")]
        },
        mcp_servers={"review": create_sdk_mcp_server("review", tools=[comment_on_line])},
        output_format={"type": "json_schema", "schema": VERDICT_SCHEMA},
        setting_sources=[],
    )
    result: ResultMessage | None = None
    async for message in query(prompt=prompt, options=options):
        if isinstance(message, ResultMessage):
            result = message
    if result is None:
        raise SystemExit("the review ended without a result")
    if result.is_error or not isinstance(result.structured_output, dict):
        print(f"review failed: {result.subtype}; {result.errors or result.result}", file=sys.stderr)
        raise SystemExit(1)
    return {
        "verdict": result.structured_output["verdict"],
        "summary": result.structured_output["summary"],
        "comments": comments,
        "resolved": result.structured_output["resolved"],
        "cost_usd": result.total_cost_usd,
        "turns": result.num_turns,
    }


async def main() -> None:
    review_dir = Path(os.environ["REVIEW_DIR"])
    token_file = Path(os.environ["ANTHROPIC_IDENTITY_TOKEN_FILE"])
    # Taken out of the environment so the Claude process never inherits them.
    request_url = os.environ.pop("ACTIONS_ID_TOKEN_REQUEST_URL")
    request_token = os.environ.pop("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    write_token(token_file, await asyncio.to_thread(fetch_oidc_token, request_url, request_token))
    refresher = asyncio.create_task(keep_token_fresh(token_file, request_url, request_token))
    try:
        instructions = Path(os.environ["REVIEW_INSTRUCTIONS"]).read_text(encoding="utf-8")
        outcome = await review(review_dir, instructions)
    finally:
        refresher.cancel()
        token_file.unlink(missing_ok=True)
    (review_dir / "result.json").write_text(json.dumps(outcome))
    print(f"verdict {outcome['verdict']}, {len(comments)} line comments, "
          f"{outcome['turns']} turns, cost ${outcome['cost_usd']}")


if __name__ == "__main__":
    asyncio.run(main())
