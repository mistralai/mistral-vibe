from __future__ import annotations

from pathlib import Path
from typing import Any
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
    def __init__(self) -> None:
        super().__init__()
        self.permission_requests: list[ToolCallUpdate] = []

    async def request_permission(
        self,
        session_id: str,
        tool_call: ToolCallUpdate,
        options: list[PermissionOption],
        **kwargs: Any,
    ) -> RequestPermissionResponse:
        self.permission_requests.append(tool_call)
        return RequestPermissionResponse(
            outcome=AllowedOutcome(outcome="selected", option_id=ToolOption.ALLOW_ONCE)
        )


def _agent() -> tuple[VibeAcpAgent, AcpSession, _PermissionRecordingClient]:
    agent = VibeAcpAgent()
    client = _PermissionRecordingClient()
    agent.client = client
    app_server = MagicMock(spec=AppServerSession)
    app_server.session_id = PARENT_SESSION_ID
    app_server.respond_to_callback = AsyncMock()
    session = AcpSession(
        session_id="acp-session",
        app_server=app_server,
        cwd=Path.cwd(),
        commands=MagicMock(),
    )
    agent.sessions[session.id] = session
    return agent, session, client


def _shell_approval(*, session_id: str, related_entry_id: str) -> PublicCallbackEntry:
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
        ),
        state=OpenCallbackState(),
    )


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
