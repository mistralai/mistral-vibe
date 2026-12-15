from __future__ import annotations

from typing import Any

import pytest

from vibe.app_server._pr_auto_fix import (
    PullRequestToolError,
    parse_pull_request_reference,
)
from vibe.app_server._unified_history_projection import project_history_entry
from vibe.app_server.models import ApprovalCallbackDetail, PublicCallbackEntry


def test_a_gitlab_merge_request_is_refused_as_gitlab() -> None:
    with pytest.raises(PullRequestToolError, match="only GitHub pull requests"):
        parse_pull_request_reference(
            "https://gitlab.com/group/sub/project/-/merge_requests/12"
        )


def _approval(tool_name: str, tool_input: dict[str, Any]) -> dict[str, Any]:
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
    ("tool_name", "pull_request", "summary"),
    [
        (
            "vibe.attach_pull_request",
            "https://github.com/o/r/pull/7",
            "Adding o/r#7 to this session's pull requests",
        ),
        (
            "vibe.detach_pull_request",
            "86105",
            "Removing #86105 from this session's pull requests",
        ),
    ],
)
def test_the_card_names_the_pull_request_and_the_change(
    tool_name: str, pull_request: str, summary: str
) -> None:
    callback = project_history_entry(
        _approval(tool_name, {"pull_request": pull_request}), ()
    )

    assert isinstance(callback, PublicCallbackEntry)
    assert isinstance(callback.detail, ApprovalCallbackDetail)
    assert callback.detail.effect.display.summary == summary
