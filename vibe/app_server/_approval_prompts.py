"""Approval prompts for Sessions whose approvals the approval gate decides.

The gate answers most runtime approval callbacks itself. Clients only see the
ones it asks the user about; the rest stay hidden and do not block the Session.
The user's answer goes back to the gate, not the runtime.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import logging
from typing import cast

from pydantic import JsonValue

from vibe.app_server.approvals import OpenApproval, RuleAnswer, UserAnswer
from vibe.app_server.approvals._tools import GatedTool, vibe_tool_name
from vibe.app_server.approvals.gate import UserChoice
from vibe.app_server.models import ApprovalCallbackOutput

logger = logging.getLogger(__name__)

APPROVAL_SHOWN = "vibe.approval_shown"
"""Stream item that shows a prompt the gate asked about."""


@dataclass(slots=True)
class ShownApproval:
    """What a prompt shows beyond the runtime's callback, and its answer."""

    tool_name: str
    required_permissions: list[JsonValue]
    reason: str | None
    answer: asyncio.Future[UserAnswer]
    output: JsonValue | None = None
    """The client's answer, shown on the callback once the runtime closes it."""


class ApprovalPrompts:
    """The gate's ``ApprovalPrompts``; tracks which approvals clients may see.

    ``show`` puts an ``APPROVAL_SHOWN`` item on the Session's event stream.
    """

    def __init__(self, show: Callable[[str, str], None]) -> None:
        self._show = show
        self._shown: dict[str, ShownApproval] = {}
        self._listeners: list[Callable[[str, str], None]] = []

    def on_shown(self, listener: Callable[[str, str], None]) -> Callable[[], None]:
        """Call ``listener(session_id, callback_id)`` whenever a prompt is shown."""
        self._listeners.append(listener)

        def stop() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return stop

    def shown(self, callback_id: str) -> ShownApproval | None:
        """The shown prompt for ``callback_id``; None while hidden."""
        return self._shown.get(callback_id)

    async def ask(
        self,
        approval: OpenApproval,
        tool: GatedTool,
        rules: RuleAnswer,
        reason: str | None,
    ) -> UserAnswer:
        shown = ShownApproval(
            tool_name=vibe_tool_name(approval.tool_id),
            required_permissions=[dict(p) for p in rules.required_permissions],
            reason=reason or rules.reason,
            answer=asyncio.get_running_loop().create_future(),
        )
        self._shown[approval.callback_id] = shown
        self._show(approval.session_id, approval.callback_id)
        for listener in tuple(self._listeners):
            try:
                listener(approval.session_id, approval.callback_id)
            except Exception:
                logger.exception("An approval shown listener failed")
        return await shown.answer

    def answer(self, callback_id: str, output: ApprovalCallbackOutput) -> bool:
        """Take a client's answer to a shown prompt; False if not shown.

        A repeated answer is accepted and ignored, like the runtime does.
        """
        shown = self._shown.get(callback_id)
        if shown is None:
            return False
        if not shown.answer.done():
            decision = output.decision
            shown.output = output.model_dump(mode="json", by_alias=True)
            shown.answer.set_result(
                UserAnswer(
                    cast(UserChoice, decision.type.value),
                    decision.path_scope.value if decision.path_scope else None,
                )
            )
        return True

    def forget(self, callback_id: str) -> None:
        """The runtime closed the approval."""
        self._shown.pop(callback_id, None)


__all__ = ["APPROVAL_SHOWN", "ApprovalPrompts", "ShownApproval"]
