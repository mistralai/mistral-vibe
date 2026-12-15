"""The ``set_pr_auto_fix`` tool: the agent turns PR auto-fix on or off.

Auto-fix lets the session wake on its own and push to a pull request. On a
pull request the user opened, asking for it in the conversation is approval
enough, as the Desktop switch is. On one someone else opened, the session
would push to their branch and wake on their reviewers' comments: the user
approves each such call, and no answer is remembered.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
import re
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

from vibe.core.git.forge_sync import (
    ForgeSyncError,
    GitHubPullRequestRef,
    read_github_pull_request_author,
    resolve_github_pull_request_number,
)
from vibe.core.session.artifact_detector import find_cli_binary

if TYPE_CHECKING:
    from vibe.core.config import VibeConfigSchema
    from vibe.utils import AgentEntrypoint

SET_PR_AUTO_FIX_TOOL_NAME = "set_pr_auto_fix"

SET_PR_AUTO_FIX_TOOL_DESCRIPTION = """\
Turn PR auto-fix on or off for a GitHub pull request. While it is on, this \
session wakes on its own when the pull request's checks fail, it conflicts \
with its base branch, or a trusted reviewer comments, and fixes it. Use it \
when the user asks you to auto-fix, watch or babysit a pull request. The user \
approves each call on a pull request someone else opened. Pass the pull \
request's number in this repository, or its github.com URL; one this \
session does not show yet is attached to it first. Leave it out when the user \
names none: it is then the only open pull request this session shows, else the \
one for the checkout's branch, and is turned on only if the user opened it. \
Auto-fix acts only while this session's checkout is \
on the pull request's branch with no uncommitted changes: when the result says \
it is not, follow the advice it gives."""

# The card asks only on a pull request someone else opened, unless the user
# set the tool to ask: the wording holds in both cases.
SET_PR_AUTO_FIX_APPROVAL_REASON = (
    "Auto-fix lets this session push to this pull request's branch and act on "
    "its reviewers' comments on its own. Vibe asks first when someone else "
    "opened the pull request."
)

_PULL_REQUEST_URL = re.compile(
    r"^https?://(?P<host>[^/\s]+)/(?P<owner>[^/\s]+)/(?P<repo>[^/\s]+)"
    r"/pull/(?P<number>\d+)(?:[/?#].*)?$"
)
_MERGE_REQUEST_URL = re.compile(r"^https?://[^\s]+/merge_requests/\d+(?:[/?#].*)?$")
_PULL_REQUEST_NUMBER = re.compile(r"^#?(?P<number>\d+)$")


class SetPrAutoFixArgs(BaseModel):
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
        strict=True,
        description="Whether auto-fix should be on. Default: on.",
    )


class SetPrAutoFixResult(BaseModel):
    pull_request: str
    url: str
    enabled: bool
    state: str
    pause_reason: str | None
    attached: bool
    message: str


class PullRequestToolError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class PullRequestReference:
    number: int
    host: str | None = None
    owner: str | None = None
    repo: str | None = None


def pull_request_tools_offered(
    config: VibeConfigSchema,
    *,
    entrypoint: AgentEntrypoint,
    sandboxed: bool,
    headless: bool,
) -> bool:
    # The PR automations' own availability, rollout flag included, so the
    # agent never holds a tool that can only fail.
    return (
        entrypoint == "desktop"
        and not sandboxed
        and not headless
        and config.enable_pr_monitoring
        and config.experimental_enable_pr_auto_fix
    )


def parse_pull_request_reference(value: str) -> PullRequestReference:
    text = value.strip()
    if match := _PULL_REQUEST_NUMBER.match(text):
        return PullRequestReference(number=int(match["number"]))
    if match := _PULL_REQUEST_URL.match(text):
        return PullRequestReference(
            number=int(match["number"]),
            host=match["host"].lower(),
            owner=match["owner"],
            repo=match["repo"],
        )
    if _MERGE_REQUEST_URL.match(text):
        raise PullRequestToolError(
            f"{text} is a GitLab merge request: only GitHub pull requests are supported"
        )
    raise PullRequestToolError(
        f"{value!r} is not a pull request number or a GitHub pull request URL"
    )


def authored_by_gh_account(pull_request: object, cwd: Path | str | None) -> bool:
    # Anything that cannot be read counts as someone else's, so it is asked.
    return gh_account_authorship(pull_request, cwd) is True


def gh_account_authorship(pull_request: object, cwd: Path | str | None) -> bool | None:
    if not isinstance(pull_request, str):
        return None
    gh_path = find_cli_binary("gh")
    if gh_path is None:
        return None
    try:
        ref = github_reference(parse_pull_request_reference(pull_request), cwd)
        login, author = read_github_pull_request_author(gh_path, "github.com", ref)
    except (PullRequestToolError, ForgeSyncError):
        return None
    if author is None:
        return None
    return author.lower() == login.lower()


def github_reference(
    reference: PullRequestReference, cwd: Path | str | None
) -> GitHubPullRequestRef:
    # The approval and the call both resolve a bare number here, so the pull
    # request approved is the one auto-fix is turned on for. Another host is
    # refused before anything is read or attached.
    if reference.host not in {None, "github.com"}:
        raise PullRequestToolError(
            f"Only github.com pull requests are supported, not {reference.host}"
        )
    if reference.owner is not None and reference.repo is not None:
        return GitHubPullRequestRef(reference.owner, reference.repo, reference.number)
    gh_path = find_cli_binary("gh")
    if gh_path is None:
        raise PullRequestToolError("The GitHub CLI (gh) is not installed")
    if cwd is None:
        raise PullRequestToolError(
            "This session has no checkout: pass the pull request's URL instead of "
            "its number"
        )
    try:
        url = resolve_github_pull_request_number(gh_path, str(cwd), reference.number)
    except ForgeSyncError as exc:
        raise PullRequestToolError(
            f"Could not find pull request #{reference.number} of this checkout's "
            f"repository: {exc}"
        ) from exc
    resolved = parse_pull_request_reference(url)
    if resolved.host != "github.com" or resolved.owner is None or resolved.repo is None:
        raise PullRequestToolError(
            f"Only github.com pull requests are supported, not {url}"
        )
    return GitHubPullRequestRef(resolved.owner, resolved.repo, resolved.number)


def checkout_pull_request(cwd: Path | str | None) -> GitHubPullRequestRef:
    gh_path = find_cli_binary("gh")
    if gh_path is None:
        raise PullRequestToolError("the GitHub CLI (gh) is not installed")
    if cwd is None:
        raise PullRequestToolError("this session has no checkout")
    try:
        url = resolve_github_pull_request_number(gh_path, str(cwd), None)
    except ForgeSyncError as exc:
        raise PullRequestToolError(
            f"no pull request was found for the checkout's branch ({exc})"
        ) from exc
    return github_reference(parse_pull_request_reference(url), cwd)


def pull_request_url(ref: GitHubPullRequestRef) -> str:
    return f"https://github.com/{ref.owner}/{ref.repo}/pull/{ref.number}"


type PrAutoFixSetter = Callable[[str, SetPrAutoFixArgs], Awaitable[SetPrAutoFixResult]]


__all__ = [
    "SET_PR_AUTO_FIX_APPROVAL_REASON",
    "SET_PR_AUTO_FIX_TOOL_DESCRIPTION",
    "SET_PR_AUTO_FIX_TOOL_NAME",
    "PrAutoFixSetter",
    "PullRequestReference",
    "PullRequestToolError",
    "SetPrAutoFixArgs",
    "SetPrAutoFixResult",
    "authored_by_gh_account",
    "checkout_pull_request",
    "gh_account_authorship",
    "github_reference",
    "parse_pull_request_reference",
    "pull_request_tools_offered",
    "pull_request_url",
]
