"""The approval gate's procedures, sent through a Session API transport.

Any Session API transport works: the gate needs ``callback/result``,
``turn/interrupt``, ``callbacks/tree`` and ``subagents/list``, which every
runtime serves. The models are the local runtime's copy of the Session API,
which is byte for byte the target runtime's.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from typing import Protocol

from pydantic import JsonValue

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    ApprovalCallback,
    DenyApproval,
    SessionModel,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    CallbackResultParams,
    CallbackResultResponse,
    CallbacksTreeParams,
    CallbacksTreeResponse,
    SubagentsListParams,
    SubagentsListResponse,
    TurnInterruptParams,
    TurnInterruptResponse,
)
from mistralai_vibe_local_harness.session_api.app_server.session.transport import (
    SessionCallbackRejectedError,
    SessionCallbackSettledError,
    SessionTurnConflictError,
)
from vibe.app_server.approvals.gate import (
    AnswerRejectedError,
    ApprovalClosedError,
    ListedSubagent,
    OpenApproval,
    SubagentLookup,
    TurnEndedError,
    UnlistedSubagent,
)

_DENY_TAKES_A_REASON = "reason" in DenyApproval.model_fields
"""Whether this Session API names a deny's reason; older ones refuse the field."""


class SessionApiRequester(Protocol):
    async def request[ResultT: SessionModel](
        self, method: str, params: SessionModel, result_type: type[ResultT]
    ) -> ResultT: ...


class SessionApiApprovalTransport:
    """``ApprovalTransport`` over one root Session's Session API transport."""

    def __init__(self, transport: SessionApiRequester) -> None:
        self._transport = transport

    async def answer(
        self, session_id: str, callback_id: str, output: Mapping[str, JsonValue]
    ) -> None:
        if not _DENY_TAKES_A_REASON and output.get("decision") == "deny":
            output = {"decision": "deny"}
        try:
            await self._transport.request(
                "app_server/session/callback/result",
                CallbackResultParams.model_validate({
                    "sessionId": session_id,
                    "result": {"callbackId": callback_id, "output": dict(output)},
                }),
                CallbackResultResponse,
            )
        except SessionCallbackRejectedError as exc:
            raise AnswerRejectedError(str(exc)) from exc
        except SessionCallbackSettledError as exc:
            raise ApprovalClosedError(str(exc)) from exc

    async def interrupt(self, session_id: str, turn_id: str, reason: str) -> None:
        try:
            await self._transport.request(
                "app_server/session/turn/interrupt",
                TurnInterruptParams(
                    session_id=session_id, expected_turn_id=turn_id, reason=reason
                ),
                TurnInterruptResponse,
            )
        except SessionTurnConflictError as exc:
            raise TurnEndedError(str(exc)) from exc

    async def open_approvals(self, root_session_id: str) -> Sequence[OpenApproval]:
        tree = await self._transport.request(
            "app_server/session/callbacks/tree",
            CallbacksTreeParams(session_id=root_session_id),
            CallbacksTreeResponse,
        )
        return [
            approval
            for item in tree.callbacks
            if (approval := open_approval(item.session_id, item.callback)) is not None
        ]

    async def subagent_profile(
        self, root_session_id: str, session_id: str
    ) -> SubagentLookup:
        # ``subagents/list`` lists direct children of one parent; walk the tree
        # breadth-first so nested subagents (e.g. grandchildren) resolve too.
        queue = deque([root_session_id])
        seen = {root_session_id}
        while queue:
            parent_id = queue.popleft()
            cursor: str | None = None
            while True:
                page = await self._transport.request(
                    "app_server/subagents/list",
                    SubagentsListParams.model_validate({
                        "parentSessionId": parent_id,
                        "page": {"cursor": cursor},
                    }),
                    SubagentsListResponse,
                )
                for subagent in page.items:
                    child_id = subagent.session.id
                    if child_id == session_id:
                        return ListedSubagent(subagent.config_name)
                    if child_id not in seen:
                        seen.add(child_id)
                        queue.append(child_id)
                cursor = page.next_cursor
                if cursor is None:
                    break
        return UnlistedSubagent()


def open_approval(
    session_id: str, callback: object, *, opened_at_ms: int | None = None
) -> OpenApproval | None:
    """The gate's view of one open callback, or None for any other kind.

    An approval with no Turn or no tool ID cannot be a permission-checked call,
    so the gate leaves it to whoever opened it.
    """
    if not isinstance(callback, ApprovalCallback):
        return None
    if callback.turn_id is None or callback.tool_id is None:
        return None
    arguments = callback.input if isinstance(callback.input, dict) else {}
    return OpenApproval(
        callback_id=callback.id,
        session_id=session_id,
        turn_id=callback.turn_id,
        tool_call_id=callback.tool_call_id,
        tool_id=callback.tool_id,
        arguments=arguments,
        # A builtin approval carries no model-visible name; a provided one does.
        builtin=callback.tool_kind == "builtin"
        or (callback.tool_kind is None and callback.name is None),
        opened_at_ms=opened_at_ms,
        outside_default_scope=bool(callback.outside_default_scope),
        resolved_path=callback.resolved_path,
    )


__all__ = ["SessionApiApprovalTransport", "SessionApiRequester", "open_approval"]
