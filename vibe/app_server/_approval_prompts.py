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
from vibe.app_server.approvals._tools import GatedTool
from vibe.app_server.approvals.gate import UserChoice
from vibe.app_server.models import ApprovalCallbackOutput, ApprovalDecisionType

logger = logging.getLogger(__name__)

APPROVAL_SHOWN = "vibe.approval_shown"
"""Stream item that shows a prompt the gate asked about."""

_NON_REMEMBERING_CHOICES = [
    choice.value
    for choice in ApprovalDecisionType
    if choice
    not in {
        ApprovalDecisionType.APPROVE_FOR_SESSION,
        ApprovalDecisionType.APPROVE_PERMANENTLY,
    }
]
_GUARD_SESSION_CHOICES = [
    choice.value
    for choice in ApprovalDecisionType
    if choice is not ApprovalDecisionType.APPROVE_PERMANENTLY
]


@dataclass(slots=True)
class ShownApproval:
    """What a prompt shows beyond the runtime's callback, and its answer."""

    tool_name: str
    required_permissions: list[JsonValue]
    reason: str | None
    answer: asyncio.Future[UserAnswer]
    choices: list[str] | None = None
    gate: str | None = None
    output: JsonValue | None = None
    """The client's answer, shown on the callback once the runtime closes it."""
    expired_reason: str | None = None


class ApprovalAnswerConflictError(RuntimeError):
    """Raised when a second answer to an approval differs from the first."""


class ApprovalPrompts:
    """The gate's ``ApprovalPrompts``; tracks which approvals clients may see.

    ``show`` puts an ``APPROVAL_SHOWN`` item on the Session's event stream.
    """

    def __init__(self, show: Callable[[str, str], None]) -> None:
        self._show = show
        self._shown: dict[str, ShownApproval] = {}
        self._answered: dict[str, JsonValue] = {}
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
        choices: list[str] | None = None
        gate: str | None = None
        if approval.outside_default_scope:
            choices = list(_NON_REMEMBERING_CHOICES)
        elif rules.held_reason is not None:
            gate = "guard"
            choices = list(_NON_REMEMBERING_CHOICES)
        elif rules.git_hold is not None:
            gate = "guard"
            choices = (
                list(_GUARD_SESSION_CHOICES)
                if rules.git_hold.can_remember
                else list(_NON_REMEMBERING_CHOICES)
            )
        shown = ShownApproval(
            # The runtime's ID, as a local Session's card names it: the card's
            # scopes and wording are keyed by it (e.g. ``file_system.bash``).
            tool_name=approval.tool_id,
            required_permissions=[dict(p) for p in rules.required_permissions],
            reason=reason or rules.reason,
            answer=asyncio.get_running_loop().create_future(),
            choices=choices,
            gate=gate,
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

        A repeated identical answer succeeds; a different one raises
        ``ApprovalAnswerConflictError``.
        """
        dumped = output.model_dump(mode="json", by_alias=True)
        if self.check_answered(callback_id, dumped, has_error=False):
            return True
        shown = self._shown.get(callback_id)
        if (
            shown is None
            or shown.answer.cancelled()
            or shown.expired_reason is not None
        ):
            return False
        if not shown.answer.done():
            decision = output.decision
            shown.output = dumped
            self._answered[callback_id] = dumped
            shown.answer.set_result(
                UserAnswer(
                    cast(UserChoice, decision.type.value),
                    decision.path_scope.value if decision.path_scope else None,
                    output.feedback,
                    allow_outside_default_scope=decision.allow_outside_default_scope,
                )
            )
        return True

    def check_answered(
        self, callback_id: str, output: JsonValue | None, *, has_error: bool
    ) -> bool:
        """Return True if ``callback_id`` was already answered identically.

        Returns False if no client answer was recorded. Raises
        ``ApprovalAnswerConflictError`` if a different answer was recorded.
        """
        previous = self._answered.get(callback_id)
        if previous is None:
            return False
        if has_error or output != previous:
            raise ApprovalAnswerConflictError(
                f"Callback {callback_id} already has another answer"
            )
        return True

    def mark_expired(self, callback_id: str, reason: str) -> None:
        shown = self._shown.get(callback_id)
        if shown is not None:
            shown.expired_reason = reason

    def forget(self, callback_id: str) -> None:
        """The runtime closed the approval."""
        self._shown.pop(callback_id, None)


__all__ = [
    "APPROVAL_SHOWN",
    "ApprovalAnswerConflictError",
    "ApprovalPrompts",
    "ShownApproval",
]
