from __future__ import annotations

from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

from acp import RequestPermissionResponse
from acp.schema import AllowedOutcome, PermissionOption, ToolCallUpdate
import pytest

from tests.stubs.fake_client import FakeClient
from vibe.acp.agent import VibeAcpAgent
from vibe.acp.session import AcpSession
from vibe.acp.utils import ToolOption
from vibe.app_server.events import CallbackRequested
from vibe.app_server.models import (
    ApprovalCallbackDetail,
    ApprovalCallbackOutput,
    ApprovalDecision,
    ApprovalDecisionType,
    EffectCallDisplay,
    OpenCallbackState,
    PublicCallbackEntry,
    PublicEntryGenerationStatus,
    ShellEffectDetail,
    ShellEffectInput,
)
from vibe.app_server.session import AppServerSession

PARENT_SESSION_ID = "parent-session"


class _PermissionRecordingClient(FakeClient):
    def __init__(self, option_id: str = ToolOption.ALLOW_ONCE) -> None:
        super().__init__()
        self.permission_requests: list[ToolCallUpdate] = []
        self.option_id = option_id

    async def request_permission(
        self,
        session_id: str,
        tool_call: ToolCallUpdate,
        options: list[PermissionOption],
        **kwargs: Any,
    ) -> RequestPermissionResponse:
        self.permission_requests.append(tool_call)
        return RequestPermissionResponse(
            outcome=AllowedOutcome(outcome="selected", option_id=self.option_id)
        )


def _agent(
    option_id: str = ToolOption.ALLOW_ONCE,
) -> tuple[VibeAcpAgent, AcpSession, _PermissionRecordingClient]:
    agent = VibeAcpAgent()
    client = _PermissionRecordingClient(option_id)
    agent.client = client
    app_server = MagicMock(spec=AppServerSession)
    app_server.session_id = PARENT_SESSION_ID
    app_server.respond_to_callback = AsyncMock()
    app_server.resources = MagicMock()
    session = AcpSession(
        session_id="acp-session",
        app_server=app_server,
        cwd=Path.cwd(),
        commands=MagicMock(),
    )
    agent.sessions[session.id] = session
    return agent, session, client


def _shell_approval(
    *,
    session_id: str,
    related_entry_id: str,
    outside_default_scope: bool | None = None,
    resolved_path: str | None = None,
    choices: list[ApprovalDecisionType] | None = None,
) -> PublicCallbackEntry:
    return PublicCallbackEntry(
        id="callback:approval-1",
        session_id=session_id,
        turn_id="turn-1",
        callback_id="approval-1",
        title="bash",
        generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
        created_at=1,
        updated_at=1,
        detail=ApprovalCallbackDetail(
            effect=ShellEffectDetail(
                tool_name="bash",
                input=ShellEffectInput(command="git push -f"),
                display=EffectCallDisplay(
                    summary="bash: git push -f", status_text="Running"
                ),
            ),
            related_entry_id=related_entry_id,
            outside_default_scope=outside_default_scope,
            resolved_path=resolved_path,
            choices=list(ApprovalDecisionType) if choices is None else choices,
        ),
        state=OpenCallbackState(),
    )


def _approval_answer(session: AcpSession) -> ApprovalCallbackOutput:
    call = cast(AsyncMock, session.app_server.respond_to_callback).await_args
    assert call is not None
    output = call.args[1]
    assert isinstance(output, ApprovalCallbackOutput)
    return output


@pytest.mark.asyncio
async def test_sub_agent_permission_request_names_the_tool_and_its_input() -> None:
    agent, session, client = _agent()
    callback = _shell_approval(session_id="child-session", related_entry_id="effect-7")

    await agent._forward_event(session, CallbackRequested(callback))

    assert client.permission_requests == [
        ToolCallUpdate(
            tool_call_id="effect-7",
            title="bash: git push -f",
            kind="execute",
            raw_input={"command": "git push -f"},
            field_meta={"tool_name": "bash", "effect_kind": "shell"},
        )
    ]


@pytest.mark.asyncio
async def test_main_agent_permission_request_refers_to_the_streamed_tool_call() -> None:
    agent, session, client = _agent()
    callback = _shell_approval(
        session_id=PARENT_SESSION_ID, related_entry_id="effect-1"
    )

    await agent._forward_event(session, CallbackRequested(callback))

    assert client.permission_requests == [ToolCallUpdate(tool_call_id="effect-1")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("option_id", "expected"),
    [
        (
            ToolOption.ALLOW_ONCE_OUTSIDE_WORKSPACE,
            ApprovalDecision(
                type=ApprovalDecisionType.APPROVE, allow_outside_default_scope=True
            ),
        ),
        (ToolOption.REJECT_ONCE, ApprovalDecision(type=ApprovalDecisionType.DENY)),
        (ToolOption.ALLOW_ONCE, ApprovalDecision(type=ApprovalDecisionType.DENY)),
        (ToolOption.ALLOW_ALWAYS, ApprovalDecision(type=ApprovalDecisionType.DENY)),
    ],
)
async def test_only_the_offered_outside_allow_once_opts_in_to_the_resolved_path(
    option_id: str, expected: ApprovalDecision
) -> None:
    agent, session, _client = _agent(option_id)
    callback = _shell_approval(
        session_id=PARENT_SESSION_ID,
        related_entry_id="effect-1",
        outside_default_scope=True,
        resolved_path="/Users/x/notes/a.md",
    )

    await agent._forward_event(session, CallbackRequested(callback))

    output = _approval_answer(session)
    assert output.decision == expected


@pytest.mark.asyncio
async def test_allow_once_inside_the_workspace_leaves_the_outside_opt_in_off() -> None:
    agent, session, _client = _agent()
    callback = _shell_approval(
        session_id=PARENT_SESSION_ID, related_entry_id="effect-1"
    )

    await agent._forward_event(session, CallbackRequested(callback))

    output = _approval_answer(session)
    assert output.decision == ApprovalDecision(type=ApprovalDecisionType.APPROVE)
    assert (
        "allowOutsideDefaultScope" not in output.model_dump(by_alias=True)["decision"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("resolved_path", "choices"),
    [
        (None, None),
        ("", None),
        ("   ", None),
        ("/Users/x/notes/a.md", [ApprovalDecisionType.DENY]),
    ],
)
async def test_outside_allow_once_it_was_not_offered_is_denied(
    resolved_path: str | None, choices: list[ApprovalDecisionType] | None
) -> None:
    agent, session, _client = _agent(ToolOption.ALLOW_ONCE_OUTSIDE_WORKSPACE)
    callback = _shell_approval(
        session_id=PARENT_SESSION_ID,
        related_entry_id="effect-1",
        outside_default_scope=True,
        resolved_path=resolved_path,
        choices=choices,
    )

    await agent._forward_event(session, CallbackRequested(callback))

    output = _approval_answer(session)
    assert output.decision == ApprovalDecision(type=ApprovalDecisionType.DENY)
