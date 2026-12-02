"""Claude's review of one pull request head, run by .github/workflows/claude-review.yml.

Inputs: the pull request's description, diff and trusted earlier comments, written to
REVIEW_DIR inside the checkout by the workflow's previous step, and the review instructions in
.github/claude-review.md. Claude runs through the Claude Agent SDK with Read, Grep and Glob,
each call checked by `allow_tool` to stay inside the checkout, plus one tool that records a
comment on a changed line. It has no shell, no network tools and no GitHub token; the OIDC
request credentials are removed from the environment before Claude starts.

The result, written to REVIEW_DIR/result.json, is the verdict ("approve" or "changes"),
a summary, the line comments and the run's cost; the workflow posts it.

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

from claude_agent_sdk import (
    ClaudeAgentOptions,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    ToolPermissionContext,
    create_sdk_mcp_server,
    query,
    tool,
)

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
    },
    "required": ["verdict", "summary"],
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


CHECKOUT = Path.cwd().resolve()
# The path argument of each file tool; a missing one means the current directory.
PATH_ARGUMENTS = {"Read": "file_path", "Grep": "path", "Glob": "path"}


def inside_checkout(value: object) -> bool:
    if not isinstance(value, str):
        return False
    return (CHECKOUT / value).resolve().is_relative_to(CHECKOUT)


async def allow_tool(
    name: str, arguments: dict[str, object], context: ToolPermissionContext
) -> PermissionResultAllow | PermissionResultDeny:
    """Allows only the file tools, and only inside the checkout: no /proc, $HOME or runner files."""
    if name not in PATH_ARGUMENTS:
        return PermissionResultDeny(message=f"{name} is not available in this review")
    paths = [arguments.get(PATH_ARGUMENTS[name], ".")]
    if name == "Glob":
        paths.append(arguments.get("pattern"))
    if name == "Grep" and "glob" in arguments:
        paths.append(arguments["glob"])
    if all(inside_checkout(path) for path in paths):
        return PermissionResultAllow()
    return PermissionResultDeny(message="only files inside the repository checkout can be read")


def fetch_oidc_token(request_url: str, request_token: str) -> str:
    url = f"{request_url}&audience={urllib.parse.quote(AUDIENCE, safe='')}"
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {request_token}"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)["value"]


async def keep_token_fresh(path: Path, request_url: str, request_token: str) -> None:
    while True:
        await asyncio.sleep(TOKEN_REFRESH_SECONDS)
        token = await asyncio.to_thread(fetch_oidc_token, request_url, request_token)
        path.write_text(token)


async def review(review_dir: Path, instructions: str) -> dict[str, object]:
    prompt = (
        f"Repository: {os.environ['GH_REPO']}\n"
        f"Pull request: #{os.environ['PR']}\n"
        f"Head commit: {os.environ['HEAD_SHA']}\n\n"
        f"The description is in {review_dir}/pr.json, the diff in {review_dir}/diff.patch and "
        f"earlier comments by trusted accounts in {review_dir}/comments.json. The checkout of "
        "the head commit is the current directory; files outside it cannot be read.\n\n"
        + instructions
    )
    options = ClaudeAgentOptions(
        model=MODEL,
        max_turns=MAX_TURNS,
        max_budget_usd=MAX_BUDGET_USD,
        tools=["Read", "Grep", "Glob"],
        allowed_tools=["mcp__review__comment_on_line"],
        can_use_tool=allow_tool,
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
        "cost_usd": result.total_cost_usd,
        "turns": result.num_turns,
    }


async def main() -> None:
    review_dir = Path(os.environ["REVIEW_DIR"])
    token_file = Path(os.environ["ANTHROPIC_IDENTITY_TOKEN_FILE"])
    # Taken out of the environment so the Claude process never inherits them.
    request_url = os.environ.pop("ACTIONS_ID_TOKEN_REQUEST_URL")
    request_token = os.environ.pop("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    token_file.write_text(await asyncio.to_thread(fetch_oidc_token, request_url, request_token))
    token_file.chmod(0o600)
    refresher = asyncio.create_task(keep_token_fresh(token_file, request_url, request_token))
    try:
        instructions = Path(".github/claude-review.md").read_text(encoding="utf-8")
        outcome = await review(review_dir, instructions)
    finally:
        refresher.cancel()
        token_file.unlink(missing_ok=True)
    (review_dir / "result.json").write_text(json.dumps(outcome))
    print(f"verdict {outcome['verdict']}, {len(comments)} line comments, "
          f"{outcome['turns']} turns, cost ${outcome['cost_usd']}")


if __name__ == "__main__":
    asyncio.run(main())
