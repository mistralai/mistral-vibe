from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

from acp.schema import ClientCapabilities
from pydantic import JsonValue
import pytest

from tests.stubs.fake_client import FakeClient
from vibe.acp.agent import VibeAcpAgent
from vibe.acp.exceptions import InvalidRequestError
from vibe.acp.session import AcpSession
from vibe.app_server.events import AppServerEvent, HistoryEntryAdded
from vibe.app_server.models import (
    CompletedEffectState,
    EffectCallDisplay,
    EffectResultDisplay,
    IdleSessionStatus,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    PublicSession,
    PublicSessionState,
    TodoEffectDetail,
    TodoEffectInput,
)
from vibe.app_server.protocol import (
    AppServerResponseError,
    ProtocolError,
    ProtocolErrorCode,
)
from vibe.app_server.session import AppServerSession


def _todo_write(entry_id: str, turn_id: str, todos: list[str]) -> HistoryEntryAdded:
    items: list[JsonValue] = [
        {"id": f"item-{index}", "content": content, "status": "pending"}
        for index, content in enumerate(todos)
    ]
    return HistoryEntryAdded(
        PublicEffectEntry(
            id=entry_id,
            session_id="session",
            turn_id=turn_id,
            created_at=1,
            updated_at=1,
            generation_status=PublicEntryGenerationStatus.COMPLETED,
            title="Todos",
            detail=TodoEffectDetail(
                tool_name="vibe.todo",
                input=TodoEffectInput.model_validate({
                    "action": "write",
                    "todos": items,
                }),
                display=EffectCallDisplay(
                    summary="Updating todos", status_text="Updating todos"
                ),
            ),
            state=CompletedEffectState(
                output={"todos": items},
                display=EffectResultDisplay(success=True, message="Updated todos"),
            ),
        )
    )


def _agent(
    capabilities: dict[str, Any],
    *events: AppServerEvent,
    state: PublicSessionState | None = None,
) -> tuple[VibeAcpAgent, AcpSession, FakeClient]:
    async def stream() -> AsyncIterator[AppServerEvent]:
        for event in events:
            yield event

    app_server = MagicMock(spec=AppServerSession)
    app_server.session_id = "session"
    app_server.events = stream
    app_server.resources = MagicMock()
    app_server.state = state
    session = AcpSession(
        session_id="session",
        app_server=cast(AppServerSession, app_server),
        cwd=Path.cwd(),
        commands=MagicMock(),
    )
    agent = VibeAcpAgent()
    client = FakeClient()
    agent.client = client
    # As the client's initialize request carries them on the wire.
    agent.client_capabilities = ClientCapabilities.model_validate(capabilities)
    agent.sessions[session.id] = session
    return agent, session, client


def _plan_messages(client: FakeClient) -> list[dict[str, Any]]:
    return [
        notification.update.model_dump(mode="json", by_alias=True, exclude_none=True)
        for notification in client._session_updates
        if notification.update.session_update.startswith("plan")
    ]


@pytest.mark.asyncio
async def test_a_client_advertising_plans_gets_one_plan_across_turns() -> None:
    agent, session, client = _agent(
        {"plan": {}},
        _todo_write("todo-1", "turn-1", ["Read", "Fix"]),
        _todo_write("todo-2", "turn-2", ["Test"]),
    )

    await agent._forward_unsolicited_events(session)

    messages = _plan_messages(client)
    assert [message["sessionUpdate"] for message in messages] == [
        "plan_update",
        "plan_update",
    ]
    assert [message["plan"]["planId"] for message in messages] == ["todo", "todo"]
    assert [message["plan"]["type"] for message in messages] == ["items", "items"]
    assert [
        [entry["content"] for entry in message["plan"]["entries"]]
        for message in messages
    ] == [["Read", "Fix"], ["Test"]]


@pytest.mark.asyncio
async def test_a_client_without_the_plan_capability_keeps_the_legacy_plan() -> None:
    agent, session, client = _agent(
        {"fs": {"readTextFile": True, "writeTextFile": True}},
        _todo_write("todo-1", "turn-1", ["Read"]),
    )

    await agent._forward_unsolicited_events(session)

    messages = _plan_messages(client)
    assert [message["sessionUpdate"] for message in messages] == ["plan"]
    assert "planId" not in messages[0]
    assert [entry["content"] for entry in messages[0]["entries"]] == ["Read"]


def _rewinding_agent(
    capabilities: dict[str, Any], rewind: AsyncMock
) -> tuple[VibeAcpAgent, FakeClient]:
    agent, session, client = _agent(capabilities)
    session.app_server.resources.sessions.rewind = rewind
    return agent, client


def _rewound() -> AsyncMock:
    return AsyncMock(
        return_value=MagicMock(message="TURN2", restore_errors=[], restored_paths=[])
    )


@pytest.mark.asyncio
async def test_a_rewind_removes_the_plan_it_dropped_the_todo_list_of() -> None:
    agent, client = _rewinding_agent({"plan": {}}, _rewound())

    await agent._rewind_extension(
        "rewind/to", {"sessionId": "session", "messageId": "message-2"}
    )

    assert _plan_messages(client) == [
        {"planId": "todo", "sessionUpdate": "plan_removed"}
    ]


@pytest.mark.asyncio
async def test_a_rewind_sends_a_legacy_client_no_plan_removal() -> None:
    agent, client = _rewinding_agent({}, _rewound())

    await agent._rewind_extension(
        "rewind/to", {"sessionId": "session", "messageId": "message-2"}
    )

    assert _plan_messages(client) == []


@pytest.mark.asyncio
async def test_a_failed_rewind_keeps_the_plan() -> None:
    error = AppServerResponseError(
        ProtocolError(code=ProtocolErrorCode.CONFLICT, message="A turn is running")
    )
    agent, client = _rewinding_agent({"plan": {}}, AsyncMock(side_effect=error))

    with pytest.raises(InvalidRequestError):
        await agent._rewind_extension(
            "rewind/to", {"sessionId": "session", "messageId": "message-2"}
        )

    assert _plan_messages(client) == []


@pytest.mark.parametrize(
    ("capabilities", "expected"),
    [({"plan": {}}, ["plan_update"]), ({}, ["plan"])],
    ids=["plans-by-id", "legacy"],
)
@pytest.mark.asyncio
async def test_session_load_replays_the_plan_in_the_client_format(
    capabilities: dict[str, Any], expected: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    state = PublicSessionState(
        event_id=0,
        session=PublicSession(
            id="session",
            title="Plans",
            preview="",
            status=IdleSessionStatus(),
            created_at=1,
            updated_at=1,
        ),
        history=[_todo_write("todo-1", "turn-1", ["Read"]).entry],
    )
    agent, _session, client = _agent(capabilities, state=state)
    monkeypatch.setattr(agent, "_load_complete_history", AsyncMock())
    monkeypatch.setattr(agent, "_send_usage_update", MagicMock())
    monkeypatch.setattr(agent, "_mode_state", MagicMock(return_value=(None, None)))
    monkeypatch.setattr(agent, "_config_options", MagicMock(return_value=None))
    monkeypatch.setattr(agent, "_trust_meta", AsyncMock(return_value=None))

    await agent.load_session(cwd=str(Path.cwd()), session_id="session")

    assert [message["sessionUpdate"] for message in _plan_messages(client)] == expected
