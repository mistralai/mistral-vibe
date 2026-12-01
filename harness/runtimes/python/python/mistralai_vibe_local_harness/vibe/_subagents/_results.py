"""Public history entries for the outcome of a subagent's Turn."""

from __future__ import annotations

from typing import Literal, cast

from pydantic import JsonValue

from mistralai_vibe_local_harness.protocol import (
    RustHarnessNotification,
    RustSubagentNotificationSource,
    RustTextContentBlock,
)
from mistralai_vibe_local_harness.session_protocol import JsonObject
from mistralai_vibe_local_harness.vibe._subagents._notifications import (
    child_session_id_of,
)
from mistralai_vibe_local_harness.vibe._subagents._paths import agent_path

AGENT_RESULT_ENTRY_TYPE = "agent_result"

_OUTCOMES: dict[str, Literal["completed", "failed", "cancelled"]] = {
    "completed": "completed",
    "failed": "failed",
    "interrupted": "cancelled",
}


def agent_result_entry(
    notification: RustHarnessNotification,
    *,
    session_id: str,
    turn_id: str | None,
    observed_at: int,
) -> JsonObject | None:
    """The parent's public entry for a subagent outcome notification, else None."""
    source = notification.source
    if not isinstance(source, RustSubagentNotificationSource):
        return None
    outcome = _OUTCOMES.get(source.status)
    if outcome is None:
        return None
    output = "\n\n".join(
        block.text
        for block in notification.content
        if isinstance(block, RustTextContentBlock) and block.text.strip()
    )
    return cast(
        JsonObject,
        {
            "type": AGENT_RESULT_ENTRY_TYPE,
            "id": f"agent-result-{notification.id}",
            "sessionId": session_id,
            "turnId": turn_id,
            "createdAt": observed_at,
            "updatedAt": observed_at,
            "generationStatus": "completed",
            "relatedEntryId": None,
            "agentPath": agent_path(source.agent_name),
            "childSessionId": child_session_id_of(notification.id),
            "outcome": outcome,
            "message": None if outcome == "completed" else notification.message,
            "output": cast(JsonValue, output or None),
        },
    )


__all__ = ["AGENT_RESULT_ENTRY_TYPE", "agent_result_entry"]
