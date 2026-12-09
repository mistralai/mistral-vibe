from __future__ import annotations

from collections.abc import Awaitable, Callable

from pydantic import BaseModel, ConfigDict, Field

SET_PR_ARCHIVE_ON_MERGE_TOOL_NAME = "set_pr_archive_on_merge"

SET_PR_ARCHIVE_ON_MERGE_TOOL_DESCRIPTION = """\
Turn "Archive session after merge" on or off for a GitHub pull request, the \
same switch as the user's checkbox on the pull request. While it is on for one \
or more pull requests, this session archives itself once all of them have \
merged and it is not working; one closed without merging keeps the session. \
Use it when the user asks you to archive this session once a pull request \
merges. Pass the pull request's number in this repository, or its github.com \
URL; one this session does not show yet is attached to it first. Leave it out \
when the user names none: turning it on then picks the only open pull request \
this session shows, else the one for the checkout's branch; turning it off \
picks the one it is on for."""


class SetPrArchiveOnMergeArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pull_request: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The pull request: its number in this session's repository "
            "(`86105` or `#86105`), or its GitHub URL. Leave it out for this "
            "session's pull request."
        ),
    )
    enabled: bool = Field(
        default=True,
        description=(
            "Whether this session should archive itself once the pull request "
            "merges. Default: on."
        ),
    )


class SetPrArchiveOnMergeResult(BaseModel):
    pull_request: str
    url: str
    archive_on_merge: bool
    attached: bool
    message: str


type PrArchiveOnMergeSetter = Callable[
    [str, SetPrArchiveOnMergeArgs], Awaitable[SetPrArchiveOnMergeResult]
]


__all__ = [
    "SET_PR_ARCHIVE_ON_MERGE_TOOL_DESCRIPTION",
    "SET_PR_ARCHIVE_ON_MERGE_TOOL_NAME",
    "PrArchiveOnMergeSetter",
    "SetPrArchiveOnMergeArgs",
    "SetPrArchiveOnMergeResult",
]
