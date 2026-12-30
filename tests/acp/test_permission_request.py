from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

from acp import RequestPermissionResponse
from acp.schema import (
    AllowedOutcome,
    FileEditToolCallContent,
    PermissionOption,
    ToolCallLocation,
    ToolCallStart,
    ToolCallUpdate,
)
import pytest

from tests.stubs.fake_client import FakeClient
from vibe.acp.agent import VibeAcpAgent
from vibe.acp.session import AcpSession
from vibe.acp.utils import ToolOption
from vibe.app_server.events import CallbackRequested, HistoryEntryAdded
from vibe.app_server.models import (
    ApprovalCallbackDetail,
    ApprovalCallbackOutput,
    ApprovalDecision,
    ApprovalDecisionType,
    EffectCallDisplay,
    FileEditEffectDetail,
    FileEditEffectInput,
    FileReadEffectDetail,
    FileReadEffectInput,
    GenericEffectDetail,
    OpenCallbackState,
    PendingEffectState,
    PublicCallbackEntry,
    PublicEffectEntry,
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
    option_id: str = ToolOption.ALLOW_ONCE, *, cwd: Path | None = None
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
        cwd=cwd or Path.cwd(),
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
    reason: str | None = None,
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
            reason=reason,
        ),
        state=OpenCallbackState(),
    )


def _file_edit_approval(
    *, session_id: str, related_entry_id: str, file_path: str
) -> PublicCallbackEntry:
    return PublicCallbackEntry(
        id="callback:approval-edit",
        session_id=session_id,
        turn_id="turn-1",
        callback_id="approval-edit",
        title="edit",
        generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
        created_at=1,
        updated_at=1,
        detail=ApprovalCallbackDetail(
            effect=FileEditEffectDetail(
                tool_name="edit",
                input=FileEditEffectInput(
                    file_path=file_path, old_string="old", new_string="new"
                ),
                display=EffectCallDisplay(
                    summary=f"edit: {file_path}", status_text="Running"
                ),
            ),
            related_entry_id=related_entry_id,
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
            status="pending",
            raw_input={"command": "git push -f"},
            field_meta={"tool_name": "bash", "effect_kind": "shell"},
        )
    ]


@pytest.mark.asyncio
async def test_main_agent_permission_request_includes_tool_details_without_repeating_content() -> (
    None
):
    agent, session, client = _agent()
    callback = _shell_approval(
        session_id=PARENT_SESSION_ID,
        related_entry_id="effect-1",
        reason="Force-pushing rewrites remote history",
    )

    await agent._forward_event(session, CallbackRequested(callback))

    assert client.permission_requests == [
        ToolCallUpdate(
            tool_call_id="effect-1",
            title="bash: git push -f",
            kind="execute",
            status=None,
            raw_input={"command": "git push -f"},
            field_meta={
                "tool_name": "bash",
                "effect_kind": "shell",
                "approval_reason": "Force-pushing rewrites remote history",
            },
        )
    ]


@pytest.mark.asyncio
async def test_file_edit_permission_request_carries_locations_and_avoids_duplicating_main_diff(
    tmp_path: Path,
) -> None:
    target = tmp_path / "app.py"
    agent, session, client = _agent()

    main_callback = _file_edit_approval(
        session_id=PARENT_SESSION_ID,
        related_entry_id="effect-main",
        file_path=str(target),
    )
    sub_callback = _file_edit_approval(
        session_id="child-session", related_entry_id="effect-sub", file_path=str(target)
    )

    await agent._forward_event(session, CallbackRequested(main_callback))
    await agent._forward_event(session, CallbackRequested(sub_callback))

    assert client.permission_requests[0] == ToolCallUpdate(
        tool_call_id="effect-main",
        title=f"edit: {target}",
        kind="edit",
        status=None,
        content=None,
        locations=[ToolCallLocation(path=str(target.resolve()))],
        raw_input={
            "filePath": str(target),
            "oldString": "old",
            "newString": "new",
            "replaceAll": False,
        },
        field_meta={"tool_name": "edit", "effect_kind": "file_edit"},
    )
    assert client.permission_requests[1].status == "pending"
    assert client.permission_requests[1].content == [
        FileEditToolCallContent(
            type="diff", path=str(target), old_text="old", new_text="new"
        )
    ]


@pytest.mark.asyncio
async def test_outside_workspace_shell_approval_uses_resolved_path_as_location(
    tmp_path: Path,
) -> None:
    external = tmp_path / "outside.txt"
    agent, session, client = _agent()
    callback = _shell_approval(
        session_id=PARENT_SESSION_ID,
        related_entry_id="effect-ext",
        outside_default_scope=True,
        resolved_path=str(external),
    )

    await agent._forward_event(session, CallbackRequested(callback))

    assert client.permission_requests[0].locations == [
        ToolCallLocation(path=str(external.resolve()))
    ]


@pytest.mark.asyncio
async def test_mcp_tool_permission_request_carries_arguments_in_raw_input() -> None:
    agent, session, client = _agent()
    callback = PublicCallbackEntry(
        id="callback:approval-mcp",
        session_id=PARENT_SESSION_ID,
        turn_id="turn-1",
        callback_id="approval-mcp",
        title="linear_create_issue",
        generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
        created_at=1,
        updated_at=1,
        detail=ApprovalCallbackDetail(
            effect=GenericEffectDetail(
                tool_name="mcp_linear.create_issue",
                input={"title": "Fix bug", "team": "VIBE"},
                display=EffectCallDisplay(
                    summary="linear_create_issue", status_text="Running"
                ),
            ),
            related_entry_id="effect-mcp",
        ),
        state=OpenCallbackState(),
    )

    await agent._forward_event(session, CallbackRequested(callback))

    assert client.permission_requests == [
        ToolCallUpdate(
            tool_call_id="effect-mcp",
            title="linear_create_issue",
            kind="other",
            status=None,
            raw_input={"title": "Fix bug", "team": "VIBE"},
            field_meta={"tool_name": "mcp_linear.create_issue", "effect_kind": "tool"},
        )
    ]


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


@pytest.mark.asyncio
async def test_relative_permission_locations_use_session_cwd_and_prefer_resolved_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    process_dir = tmp_path / "process"
    workspace = tmp_path / "workspace"
    authoritative = tmp_path / "real" / "main.py"
    process_dir.mkdir()
    workspace.mkdir()
    authoritative.parent.mkdir()
    monkeypatch.chdir(process_dir)

    agent, session, client = _agent(cwd=workspace)

    # Without resolved_path, resolve relative paths against session.cwd, not process cwd.
    edit_relative = _file_edit_approval(
        session_id=PARENT_SESSION_ID,
        related_entry_id="effect-rel",
        file_path="src/main.py",
    )
    # With authoritative resolved_path, prefer it over input.file_path.
    edit_authoritative = PublicCallbackEntry(
        id="callback:approval-auth",
        session_id=PARENT_SESSION_ID,
        turn_id="turn-1",
        callback_id="approval-auth",
        title="edit: src/main.py",
        generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
        created_at=1,
        updated_at=1,
        detail=ApprovalCallbackDetail(
            effect=FileEditEffectDetail(
                tool_name="edit",
                display=EffectCallDisplay(
                    summary="edit: src/main.py", status_text="Editing src/main.py"
                ),
                input=FileEditEffectInput(
                    file_path="src/main.py",
                    old_string="old",
                    new_string="new",
                    replace_all=False,
                ),
            ),
            resolved_path=str(authoritative),
        ),
        state=OpenCallbackState(),
    )
    # File reads keep offset/limit range metadata while using authoritative resolved_path.
    read_authoritative = PublicCallbackEntry(
        id="callback:approval-read",
        session_id=PARENT_SESSION_ID,
        turn_id="turn-1",
        callback_id="approval-read",
        title="read_file: src/main.py",
        generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
        created_at=1,
        updated_at=1,
        detail=ApprovalCallbackDetail(
            effect=FileReadEffectDetail(
                tool_name="read_file",
                display=EffectCallDisplay(
                    summary="read_file: src/main.py", status_text="Reading src/main.py"
                ),
                input=FileReadEffectInput(file_path="src/main.py", offset=10, limit=50),
            ),
            resolved_path=str(authoritative),
        ),
        state=OpenCallbackState(),
    )

    await agent._forward_event(session, CallbackRequested(edit_relative))
    await agent._forward_event(session, CallbackRequested(edit_authoritative))
    await agent._forward_event(session, CallbackRequested(read_authoritative))

    assert client.permission_requests[0].locations == [
        ToolCallLocation(path=str((workspace / "src/main.py").resolve()))
    ]
    assert client.permission_requests[1].locations == [
        ToolCallLocation(path=str(authoritative.resolve()))
    ]
    assert client.permission_requests[2].locations == [
        ToolCallLocation(
            path=str(authoritative.resolve()),
            field_meta={"type": "file_range", "offset": 10, "limit": 50},
        )
    ]


@pytest.mark.asyncio
async def test_streamed_tool_call_and_permission_locations_match_for_relative_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    process_dir = tmp_path / "process"
    workspace = tmp_path / "workspace"
    process_dir.mkdir()
    workspace.mkdir()
    monkeypatch.chdir(process_dir)

    agent, session, client = _agent(cwd=workspace)
    effect = FileEditEffectDetail(
        tool_name="edit",
        input=FileEditEffectInput(
            file_path="src/main.py", old_string="old", new_string="new"
        ),
        display=EffectCallDisplay(
            summary="edit: src/main.py", status_text="Editing src/main.py"
        ),
    )
    entry = PublicEffectEntry(
        id="effect-rel",
        session_id=PARENT_SESSION_ID,
        turn_id="turn-1",
        title="edit",
        generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
        created_at=1,
        updated_at=1,
        detail=effect,
        state=PendingEffectState(),
    )
    callback = _file_edit_approval(
        session_id=PARENT_SESSION_ID,
        related_entry_id="effect-rel",
        file_path="src/main.py",
    )

    await agent._forward_event(session, HistoryEntryAdded(entry))
    await agent._forward_event(session, CallbackRequested(callback))

    expected = [ToolCallLocation(path=str((workspace / "src/main.py").resolve()))]
    streamed = client._session_updates[0].update
    assert isinstance(streamed, ToolCallStart)
    assert streamed.locations == expected
    assert client.permission_requests[0].locations == expected


class _UnansweredPermissionClient(FakeClient):
    def __init__(self) -> None:
        super().__init__()
        self.withdrawn = asyncio.Event()

    async def request_permission(
        self,
        session_id: str,
        tool_call: ToolCallUpdate,
        options: list[PermissionOption],
        **kwargs: Any,
    ) -> RequestPermissionResponse:
        try:
            await asyncio.Event().wait()
        finally:
            self.withdrawn.set()
        raise AssertionError("unreachable")


@pytest.mark.asyncio
async def test_a_timed_out_approval_withdraws_its_permission_request() -> None:
    agent, session, _client = _agent()
    client = _UnansweredPermissionClient()
    agent.client = client
    callback = _shell_approval(
        session_id=PARENT_SESSION_ID, related_entry_id="effect-1"
    )
    closed = asyncio.Event()

    async def wait_for_callback_close(callback_id: str) -> None:
        assert callback_id == callback.callback_id
        await closed.wait()

    cast(MagicMock, session.app_server).wait_for_callback_close = AsyncMock(
        side_effect=wait_for_callback_close
    )

    forwarding = asyncio.create_task(
        agent._forward_event(session, CallbackRequested(callback))
    )
    await asyncio.sleep(0.05)
    assert not forwarding.done()
    closed.set()

    await asyncio.wait_for(forwarding, timeout=5)
    await asyncio.wait_for(client.withdrawn.wait(), timeout=5)
    cast(AsyncMock, session.app_server.respond_to_callback).assert_not_awaited()
