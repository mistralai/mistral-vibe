from __future__ import annotations

from typing import Any

import pytest

from vibe.app_server._unified_history_projection import project_history_entry
from vibe.app_server.models import ApprovalCallbackDetail, PublicCallbackEntry


def _approval(tool_input: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "approval-1",
        "sessionId": "session-1",
        "turnId": "turn-1",
        "type": "callback",
        "callbackId": "approval-1",
        "title": "Approve vibe.set_pr_archive_on_merge",
        "createdAt": 1,
        "updatedAt": 1,
        "generationStatus": "in_progress",
        "relatedEntryId": "effect-1",
        "detail": {
            "kind": "approval",
            "effect": {
                "kind": "tool",
                "toolName": "vibe.set_pr_archive_on_merge",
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
        ({"pull_request": "86105"}, "Turning on archive after merge for #86105"),
        (
            {"pull_request": "#86105", "enabled": False},
            "Turning off archive after merge for #86105",
        ),
    ],
)
def test_a_configured_card_names_the_switch_it_changes(
    tool_input: dict[str, Any], summary: str
) -> None:
    callback = project_history_entry(_approval(tool_input), ())

    assert isinstance(callback, PublicCallbackEntry)
    assert isinstance(callback.detail, ApprovalCallbackDetail)
    assert callback.detail.effect.display.summary == summary
