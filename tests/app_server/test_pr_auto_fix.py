from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from pydantic import ValidationError
import pytest

from vibe.app_server import _pr_auto_fix as pr_auto_fix_module
from vibe.app_server._pr_auto_fix import (
    SET_PR_AUTO_FIX_APPROVAL_REASON,
    PullRequestReference,
    PullRequestToolError,
    SetPrAutoFixArgs,
    authored_by_gh_account,
    gh_account_authorship,
    github_reference,
    parse_pull_request_reference,
    pull_request_tools_offered,
)
from vibe.app_server._pr_auto_merge import (
    SET_PR_AUTO_MERGE_APPROVAL_REASON,
    SET_PR_AUTO_MERGE_OFF_APPROVAL_REASON,
    SetPrAutoMergeArgs,
)
from vibe.app_server._unified_history_projection import project_history_entry
from vibe.app_server.models import (
    ApprovalCallbackDetail,
    ApprovalDecisionType,
    PublicCallbackEntry,
)
from vibe.core.git.forge_sync import ForgeSyncError, GitHubPullRequestRef


@pytest.mark.parametrize(
    ("value", "reference"),
    [
        ("86105", PullRequestReference(number=86105)),
        (" #86105 ", PullRequestReference(number=86105)),
        (
            "https://github.com/mistralai/dashboard/pull/86105",
            PullRequestReference(
                number=86105, host="github.com", owner="mistralai", repo="dashboard"
            ),
        ),
        (
            "https://GitHub.com/mistralai/dashboard/pull/86105/files#diff-1",
            PullRequestReference(
                number=86105, host="github.com", owner="mistralai", repo="dashboard"
            ),
        ),
    ],
)
def test_a_pull_request_is_named_by_number_or_url(
    value: str, reference: PullRequestReference
) -> None:
    assert parse_pull_request_reference(value) == reference


@pytest.mark.parametrize(
    "value", ["the login fix", "https://github.com/mistralai/dashboard/issues/1", "#"]
)
def test_anything_else_is_refused(value: str) -> None:
    with pytest.raises(PullRequestToolError, match="not a pull request"):
        parse_pull_request_reference(value)


def _approval(
    tool_input: dict[str, Any], tool_name: str = "vibe.set_pr_auto_fix"
) -> dict[str, Any]:
    return {
        "id": "approval-1",
        "sessionId": "session-1",
        "turnId": "turn-1",
        "type": "callback",
        "callbackId": "approval-1",
        "title": f"Approve {tool_name}",
        "createdAt": 1,
        "updatedAt": 1,
        "generationStatus": "in_progress",
        "relatedEntryId": "effect-1",
        "detail": {
            "kind": "approval",
            "effect": {
                "kind": "tool",
                "toolName": tool_name,
                "input": tool_input,
                "display": {"summary": "runtime", "statusText": "runtime"},
            },
            "relatedEntryId": "effect-1",
        },
        "state": {"status": "open"},
    }


@pytest.mark.parametrize(
    ("tool_input", "summary"),
    [
        ({"pull_request": "86105"}, "Turning on auto-fix for #86105"),
        (
            {"pull_request": "86105", "enabled": False},
            "Turning off auto-fix for #86105",
        ),
        (
            {"pull_request": "https://github.com/o/r/pull/7/files"},
            "Turning on auto-fix for o/r#7",
        ),
        (
            {"pull_request": "https://github.example.com/o/r/pull/7"},
            "Turning on auto-fix for https://github.example.com/o/r/pull/7",
        ),
        ({"pull_request": "o/r#7"}, "Turning on auto-fix for o/r#7"),
        ({}, "Turning on auto-fix for this session's pull request"),
        ({"enabled": False}, "Turning off auto-fix for this session's pull request"),
    ],
)
def test_the_approval_card_names_the_change_says_why_and_remembers_nothing(
    tool_input: dict[str, Any], summary: str
) -> None:
    callback = project_history_entry(_approval(tool_input), ())

    assert isinstance(callback, PublicCallbackEntry)
    assert isinstance(callback.detail, ApprovalCallbackDetail)
    assert callback.detail.effect.display.summary == summary
    assert callback.detail.reason == SET_PR_AUTO_FIX_APPROVAL_REASON
    assert callback.detail.choices == [
        ApprovalDecisionType.APPROVE,
        ApprovalDecisionType.DENY,
        ApprovalDecisionType.CANCEL_TURN,
    ]


@pytest.mark.parametrize(
    ("tool_input", "summary", "reason"),
    [
        (
            {"pull_request": "https://github.com/o/r/pull/7"},
            "Turning on auto-merge for o/r#7",
            SET_PR_AUTO_MERGE_APPROVAL_REASON,
        ),
        (
            {"pull_request": "7", "enabled": False},
            "Turning off auto-merge for #7",
            SET_PR_AUTO_MERGE_OFF_APPROVAL_REASON,
        ),
    ],
)
def test_the_auto_merge_card_names_the_change_says_why_and_remembers_nothing(
    tool_input: dict[str, Any], summary: str, reason: str
) -> None:
    callback = project_history_entry(
        _approval(tool_input, tool_name="vibe.set_pr_auto_merge"), ()
    )

    assert isinstance(callback, PublicCallbackEntry)
    assert isinstance(callback.detail, ApprovalCallbackDetail)
    assert callback.detail.effect.display.summary == summary
    assert callback.detail.reason == reason
    assert callback.detail.choices == [
        ApprovalDecisionType.APPROVE,
        ApprovalDecisionType.DENY,
        ApprovalDecisionType.CANCEL_TURN,
    ]


@pytest.mark.parametrize("args", [SetPrAutoFixArgs, SetPrAutoMergeArgs])
@pytest.mark.parametrize("enabled", ["false", 0, "true", 1])
def test_enabled_must_be_a_boolean_so_the_card_names_the_change_the_call_makes(
    args: type[SetPrAutoFixArgs | SetPrAutoMergeArgs], enabled: object
) -> None:
    with pytest.raises(ValidationError):
        args.model_validate({"pull_request": "1", "enabled": enabled})


class _Reader:
    def __init__(
        self, login: str = "me", author: str | None = "me", fails: bool = False
    ) -> None:
        self.login = login
        self.author = author
        self.fails = fails
        self.read: list[GitHubPullRequestRef] = []

    def __call__(
        self, _gh: str, _host: str, ref: GitHubPullRequestRef
    ) -> tuple[str, str | None]:
        self.read.append(ref)
        if self.fails:
            raise ForgeSyncError("gh is signed out")
        return self.login, self.author


@pytest.fixture
def reader(monkeypatch: pytest.MonkeyPatch) -> _Reader:
    fake = _Reader()
    monkeypatch.setattr(pr_auto_fix_module, "find_cli_binary", lambda _name: "gh")
    monkeypatch.setattr(pr_auto_fix_module, "read_github_pull_request_author", fake)
    return fake


@pytest.mark.parametrize(
    ("author", "fails", "own"),
    [
        pytest.param("me", False, True, id="opened-by-the-gh-account"),
        pytest.param("Me", False, True, id="logins-ignore-case"),
        pytest.param("someone", False, False, id="opened-by-someone-else"),
        pytest.param(None, False, False, id="a-deleted-account"),
        pytest.param("me", True, False, id="a-failed-read"),
    ],
)
def test_a_pull_request_is_own_when_the_gh_account_opened_it(
    reader: _Reader, author: str | None, fails: bool, own: bool
) -> None:
    reader.author = author
    reader.fails = fails

    assert authored_by_gh_account("https://github.com/o/r/pull/7", None) is own
    assert reader.read == [GitHubPullRequestRef("o", "r", 7)]


def test_a_bare_number_is_the_pull_request_gh_resolves_in_the_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reader: _Reader
) -> None:
    asked: list[tuple[str, int]] = []
    monkeypatch.setattr(
        pr_auto_fix_module,
        "resolve_github_pull_request_number",
        lambda _gh, cwd, number: (
            asked.append((cwd, number)) or f"https://github.com/o/r/pull/{number}"
        ),
    )

    assert authored_by_gh_account("#7", tmp_path) is True
    assert asked == [(str(tmp_path), 7)]
    assert reader.read == [GitHubPullRequestRef("o", "r", 7)]


@pytest.mark.parametrize(
    ("resolved", "error"),
    [
        pytest.param(
            ForgeSyncError("no GitHub remote"),
            "Could not find pull request #7",
            id="gh-fails",
        ),
        pytest.param(
            "https://github.example.com/o/r/pull/7",
            "Only github.com pull requests are supported",
            id="ghe-remote",
        ),
    ],
)
def test_a_bare_number_gh_cannot_resolve_on_github_com_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    resolved: str | ForgeSyncError,
    error: str,
) -> None:
    def resolve(_gh: str, _cwd: str, _number: int) -> str:
        if isinstance(resolved, ForgeSyncError):
            raise resolved
        return resolved

    monkeypatch.setattr(pr_auto_fix_module, "find_cli_binary", lambda _name: "gh")
    monkeypatch.setattr(
        pr_auto_fix_module, "resolve_github_pull_request_number", resolve
    )

    with pytest.raises(PullRequestToolError, match=error):
        github_reference(PullRequestReference(number=7), tmp_path)


@pytest.mark.parametrize(
    "pull_request",
    [
        pytest.param("https://github.example.com/o/r/pull/7", id="ghe"),
        pytest.param("the login fix", id="unparsable"),
        pytest.param(7, id="not-a-string"),
        pytest.param("7", id="a-number-without-a-checkout"),
    ],
)
def test_what_cannot_be_read_counts_as_someone_else_s(
    reader: _Reader, pull_request: object
) -> None:
    assert authored_by_gh_account(pull_request, None) is False
    assert gh_account_authorship(pull_request, None) is None
    assert reader.read == []


@pytest.mark.parametrize(
    ("change", "offered"),
    [
        pytest.param({}, True, id="desktop-with-auto-fix-on"),
        pytest.param(
            {"experimental_enable_pr_auto_fix": False}, False, id="rollout-off"
        ),
        pytest.param({"enable_pr_monitoring": False}, False, id="monitoring-off"),
        pytest.param({"entrypoint": "cli"}, False, id="cli"),
        pytest.param({"sandboxed": True}, False, id="sandbox"),
        pytest.param({"headless": True}, False, id="headless"),
    ],
)
def test_the_tool_is_offered_only_where_auto_fix_can_run(
    change: dict[str, Any], offered: bool
) -> None:
    setting = {
        "enable_pr_monitoring": True,
        "experimental_enable_pr_auto_fix": True,
        "entrypoint": "desktop",
        "sandboxed": False,
        "headless": False,
    } | change
    config = SimpleNamespace(
        enable_pr_monitoring=setting["enable_pr_monitoring"],
        experimental_enable_pr_auto_fix=setting["experimental_enable_pr_auto_fix"],
    )

    assert (
        pull_request_tools_offered(
            cast(Any, config),
            entrypoint=setting["entrypoint"],
            sandboxed=setting["sandboxed"],
            headless=setting["headless"],
        )
        is offered
    )
