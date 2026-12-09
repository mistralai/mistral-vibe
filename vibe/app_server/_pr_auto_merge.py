from __future__ import annotations

from collections.abc import Awaitable, Callable

from pydantic import BaseModel, ConfigDict, Field

SET_PR_AUTO_MERGE_TOOL_NAME = "set_pr_auto_merge"

SET_PR_AUTO_MERGE_TOOL_DESCRIPTION = """\
Turn GitHub auto-merge on or off for a pull request. While it is on, GitHub \
merges the pull request with the repository's default merge method once its \
required reviews and checks pass. Use it only when the user asks you to turn \
auto-merge on or off. The user approves each call on a pull request someone \
else opened. Pass the pull request's number in this repository, or its \
github.com URL; one this session does not show yet is attached to it first. \
When GitHub refuses (auto-merge not allowed on the repository, a draft, no \
permission, or a pull request it would merge right away), the call fails with \
GitHub's reason: tell the user."""

# The card asks only on a pull request someone else opened, unless the user
# set the tool to ask: the wording holds in both cases.
SET_PR_AUTO_MERGE_APPROVAL_REASON = (
    "Auto-merge merges this pull request as soon as it is approved and its "
    "checks pass, and its reviewers see it turned on. Vibe asks first when "
    "someone else opened the pull request."
)
SET_PR_AUTO_MERGE_OFF_APPROVAL_REASON = (
    "Turning auto-merge off cancels this pull request's auto-merge on GitHub, "
    "and its author sees it turned off. Vibe asks first when someone else "
    "opened the pull request."
)


class SetPrAutoMergeArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pull_request: str = Field(
        min_length=1,
        description=(
            "The pull request: its number in this session's repository "
            "(`86105` or `#86105`), or its GitHub URL."
        ),
    )
    enabled: bool = Field(
        default=True,
        strict=True,
        description="Whether auto-merge should be on. Default: on.",
    )


class SetPrAutoMergeResult(BaseModel):
    pull_request: str
    url: str
    enabled: bool
    attached: bool
    message: str


def set_pr_auto_merge_approval_reason(arguments: object) -> str:
    if isinstance(arguments, dict) and arguments.get("enabled", True) is False:
        return SET_PR_AUTO_MERGE_OFF_APPROVAL_REASON
    return SET_PR_AUTO_MERGE_APPROVAL_REASON


type PrAutoMergeSetter = Callable[
    [str, SetPrAutoMergeArgs], Awaitable[SetPrAutoMergeResult]
]


__all__ = [
    "SET_PR_AUTO_MERGE_APPROVAL_REASON",
    "SET_PR_AUTO_MERGE_OFF_APPROVAL_REASON",
    "SET_PR_AUTO_MERGE_TOOL_DESCRIPTION",
    "SET_PR_AUTO_MERGE_TOOL_NAME",
    "PrAutoMergeSetter",
    "SetPrAutoMergeArgs",
    "SetPrAutoMergeResult",
    "set_pr_auto_merge_approval_reason",
]
