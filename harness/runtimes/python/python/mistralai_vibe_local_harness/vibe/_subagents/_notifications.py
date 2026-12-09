"""Durable parent notification construction and queue transitions."""

from __future__ import annotations

import asyncio
from typing import Literal

from mistralai_vibe_local_harness.protocol import (
    RustContentBlock,
    RustHarnessNotification,
    RustSubagentNotificationSource,
    RustTextContentBlock,
)
from mistralai_vibe_local_harness.vibe._subagents._models import (
    ChildSessionRecord,
    ChildTurnOutcome,
    CompletedChildTurnOutcome,
    FailedChildTurnOutcome,
    PendingChildNotification,
    SubagentRuntimeState,
)


class ParentInputFullError(RuntimeError):
    """The parent holds as much pending input as it takes, until its next commit.

    ``committed`` is set when the parent next commits input to its model, which
    frees room; the notification stays with the sender to deliver again then.
    """

    def __init__(self, committed: asyncio.Event) -> None:
        super().__init__("parent pending input is full")
        self.committed = committed


def pending_notification(
    state: SubagentRuntimeState, child: ChildSessionRecord, outcome: ChildTurnOutcome
) -> PendingChildNotification:
    if isinstance(outcome, CompletedChildTurnOutcome):
        status: Literal["completed", "failed", "interrupted"] = "completed"
        level: Literal["info", "warning", "error"] = "info"
        message = f"Subagent {child.agent_name} completed turn {outcome.generation}."
        content: list[RustContentBlock] = [
            RustTextContentBlock(text=outcome.final_answer)
        ]
    elif isinstance(outcome, FailedChildTurnOutcome):
        status = "failed"
        level = "error"
        message = outcome.failure.message
        content = []
    else:
        status = "interrupted"
        level = "warning"
        message = outcome.reason
        content = []
    return PendingChildNotification(
        sequence=state.notifications.next_sequence,
        agent_name=child.agent_name,
        generation=outcome.generation,
        notification=RustHarnessNotification(
            id=notification_id(child, outcome),
            source=RustSubagentNotificationSource(
                agent_name=child.agent_name, status=status
            ),
            level=level,
            message=message,
            content=content,
        ),
    )


def notification_id(child: ChildSessionRecord, outcome: ChildTurnOutcome) -> str:
    # Durable: `child_session_id_of` reads the child Session back from this ID
    # for the public `agent_result` entry, so a format change must update it.
    return f"subagent:{child.child_session_id}:{child.agent_name}:{outcome.generation}:{outcome.type}"


def child_session_id_of(notification_id: str) -> str | None:
    """The child session ID that `notification_id` embeds, else None."""
    prefix, _, rest = notification_id.partition(":")
    child_session_id = rest.partition(":")[0]
    return child_session_id if prefix == "subagent" and child_session_id else None


__all__ = [
    "ParentInputFullError",
    "child_session_id_of",
    "notification_id",
    "pending_notification",
]
