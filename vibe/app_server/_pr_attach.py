from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from vibe.core.config import VibeConfigSchema
    from vibe.utils import AgentEntrypoint

ATTACH_PULL_REQUEST_TOOL_NAME = "attach_pull_request"
DETACH_PULL_REQUEST_TOOL_NAME = "detach_pull_request"

ATTACH_PULL_REQUEST_TOOL_DESCRIPTION = """\
Add a GitHub pull request to this session's pull requests, the list the user \
sees in the session, so its status stays up to date there. Vibe adds the pull \
requests this session opens with `gh pr create` or checks out on its own: use \
this tool for one it cannot see, such as a pull request opened by a script, a \
skill, `gh api` or the browser, or one the user asks you to review or follow. \
It turns on no automation. Pass the pull request's number in this \
repository, or its github.com URL. GitLab merge requests are not supported."""

DETACH_PULL_REQUEST_TOOL_DESCRIPTION = """\
Remove a pull request from this session's pull requests: this session's \
auto-fix and archive after merge for it are turned off, and Vibe no longer \
adds it on its own. It changes nothing on GitHub: auto-merge stays as it is. \
Use it when the user asks you to stop following a pull request. Only a \
top-level session can remove one. Pass the pull request's number or its \
github.com URL."""

_PULL_REQUEST_DESCRIPTION = (
    "The pull request: its number in this session's repository (`86105` or "
    "`#86105`), or its GitHub URL."
)


class AttachPullRequestArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pull_request: str = Field(min_length=1, description=_PULL_REQUEST_DESCRIPTION)


class AttachPullRequestResult(BaseModel):
    pull_request: str
    url: str
    attached: bool
    message: str


class DetachPullRequestArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pull_request: str = Field(min_length=1, description=_PULL_REQUEST_DESCRIPTION)


class DetachPullRequestResult(BaseModel):
    pull_request: str
    url: str
    message: str


def pull_request_list_tools_offered(
    config: VibeConfigSchema,
    *,
    entrypoint: AgentEntrypoint,
    sandboxed: bool,
    headless: bool,
) -> bool:
    return (
        entrypoint in {"cli", "desktop"}
        and not sandboxed
        and not headless
        and config.enable_pr_monitoring
    )


type PullRequestAttacher = Callable[
    [str, AttachPullRequestArgs], Awaitable[AttachPullRequestResult]
]
type PullRequestDetacher = Callable[
    [str, DetachPullRequestArgs], Awaitable[DetachPullRequestResult]
]


__all__ = [
    "ATTACH_PULL_REQUEST_TOOL_DESCRIPTION",
    "ATTACH_PULL_REQUEST_TOOL_NAME",
    "DETACH_PULL_REQUEST_TOOL_DESCRIPTION",
    "DETACH_PULL_REQUEST_TOOL_NAME",
    "AttachPullRequestArgs",
    "AttachPullRequestResult",
    "DetachPullRequestArgs",
    "DetachPullRequestResult",
    "PullRequestAttacher",
    "PullRequestDetacher",
    "pull_request_list_tools_offered",
]
