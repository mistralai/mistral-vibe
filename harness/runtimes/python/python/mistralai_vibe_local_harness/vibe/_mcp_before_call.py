# Twin: mistralai.vibe.harness.runtime._mcp_before_call
# ruff: noqa: I002
"""What the model reads when an MCP tool call failed before `tools/call` was sent.

The Vibe local harness and the agents_sdk runtime each ship a copy, so a model reads
the same sentence on both hosts for the same failure.
"""

from typing import Literal

type BeforeCallStep = Literal["initialize", "tools/list"]

_FAILED_STEP: dict[BeforeCallStep, str] = {
    "initialize": "Opening the MCP session failed before the call",
    "tools/list": "Listing the server's tools failed before the call",
}


def before_call_note(step: BeforeCallStep, *, retry_cannot_help: bool) -> str:
    """Name the step that failed, say the tool did not run, and whether to call it again.

    *retry_cannot_help* is for a failure that repeats until the user acts, such as a
    refused credential or a server that is not there.
    """
    advice = (
        "Calling it again will not help: tell the user."
        if retry_cannot_help
        else "Calling it again repeats no side effect."
    )
    return f"{_FAILED_STEP[step]}, so the tool did not run. {advice}"
