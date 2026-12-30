from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

from acp.schema import (
    Annotations,
    ClientCapabilities,
    Implementation,
    TextContentBlock as AcpTextContentBlock,
    UserMessageChunk,
)
import pytest

from tests.stubs.fake_client import FakeClient
from vibe.acp.agent import VibeAcpAgent
from vibe.acp.commands.registry import AcpCommandRegistry
from vibe.acp.exceptions import InvalidRequestError
from vibe.acp.session import AcpSession
from vibe.app_server.events import AppServerEvent, HistoryEntryAdded
from vibe.app_server.models import (
    PreparedPrompt,
    PublicEntryGenerationStatus,
    PublicMessageEntry,
    TextContentBlock,
)
from vibe.app_server.session import AppServerSession

QUEUED_MESSAGE_ID = "queued-message"
DELEGATED_AUTH_META = {"browser-auth-delegated": True}


def _message(entry_id: str, role: str, text: str) -> PublicMessageEntry:
    return PublicMessageEntry(
        id=entry_id,
        session_id="session",
        turn_id="turn-1",
        created_at=1,
        updated_at=1,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        role=cast(Any, role),
        content=[TextContentBlock(text=text)],
    )


def _agent(
    client_name: str | None, client_meta: dict[str, Any] | None = None
) -> tuple[VibeAcpAgent, FakeClient]:
    async def act(text: str, **kwargs: Any) -> AsyncIterator[AppServerEvent]:
        yield HistoryEntryAdded(_message(kwargs["client_message_id"], "user", text))
        yield HistoryEntryAdded(_message(QUEUED_MESSAGE_ID, "user", "queued"))
        yield HistoryEntryAdded(_message("answer", "assistant", "hi"))

    async def prepare_prompt(text: str, **_: Any) -> PreparedPrompt:
        return PreparedPrompt(display_text=text, prompt_text=text)

    app_server = MagicMock(spec=AppServerSession)
    app_server.turn_active = False
    app_server.unsolicited_events_pending = False
    app_server.resources = MagicMock()
    app_server.resources.workspace.prepare_prompt = prepare_prompt
    app_server.resources.feedback.should_show = AsyncMock(return_value=False)
    app_server.state.turns = []
    app_server.act = MagicMock(side_effect=act)
    session = AcpSession(
        session_id="session",
        app_server=cast(AppServerSession, app_server),
        cwd=Path.cwd(),
        commands=AcpCommandRegistry(),
    )
    agent = VibeAcpAgent()
    client = FakeClient()
    agent.client = client
    agent.client_capabilities = ClientCapabilities(field_meta=client_meta)
    agent.client_info = (
        Implementation(name=client_name, version="1.0.0") if client_name else None
    )
    agent.sessions[session.id] = session
    cast(Any, agent)._send_usage_update = MagicMock()
    cast(Any, agent)._usage = MagicMock(return_value=None)
    return agent, client


def _user_chunks(client: FakeClient) -> list[UserMessageChunk]:
    return [
        notification.update
        for notification in client._session_updates
        if isinstance(notification.update, UserMessageChunk)
    ]


async def _send(agent: VibeAcpAgent, text: str) -> None:
    await agent.prompt("session", [AcpTextContentBlock(type="text", text=text)])


def _echoed_prompts(client: FakeClient) -> list[str]:
    return [
        cast(AcpTextContentBlock, chunk.content).text
        for chunk in _user_chunks(client)
        if chunk.message_id != QUEUED_MESSAGE_ID
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("client_name", "client_meta"),
    [
        (None, None),
        ("zed", None),
        ("JetBrains.IntelliJ", DELEGATED_AUTH_META),
        ("other-client", DELEGATED_AUTH_META),
    ],
)
async def test_prompt_is_not_echoed_back_to_the_client_that_sent_it(
    client_name: str | None, client_meta: dict[str, Any] | None
) -> None:
    agent, client = _agent(client_name, client_meta)

    await _send(agent, "hello")

    assert [chunk.message_id for chunk in _user_chunks(client)] == [QUEUED_MESSAGE_ID]


@pytest.mark.asyncio
async def test_slash_command_is_not_echoed_back_to_the_client_that_sent_it() -> None:
    agent, client = _agent("zed")

    await _send(agent, "/help")

    assert _user_chunks(client) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["hello", "/help"])
async def test_vscode_extension_gets_its_prompt_echoed_to_acknowledge_it(
    text: str,
) -> None:
    agent, client = _agent("mistral-vibe-vscode")

    await _send(agent, text)

    assert _echoed_prompts(client) == [text]
    if text == "hello":
        assert _user_chunks(client)[-1].message_id == QUEUED_MESSAGE_ID


@pytest.mark.asyncio
async def test_vscode_extension_fully_filtered_prompt_is_rejected_without_unacknowledged_end_turn() -> (
    None
):
    agent, client = _agent("mistral-vibe-vscode")

    with pytest.raises(
        InvalidRequestError, match="Prompt contains no content for the assistant"
    ):
        await agent.prompt(
            "session",
            [
                AcpTextContentBlock(
                    type="text",
                    text="USER_ONLY",
                    annotations=Annotations(audience=["user"]),
                )
            ],
        )

    assert _user_chunks(client) == []
    cast(Any, agent.sessions["session"].app_server).act.assert_not_called()


@pytest.mark.asyncio
async def test_vscode_extension_mixed_prompt_still_echoes_assistant_text() -> None:
    agent, client = _agent("mistral-vibe-vscode")

    await agent.prompt(
        "session",
        [
            AcpTextContentBlock(
                type="text",
                text="USER_ONLY",
                annotations=Annotations(audience=["user"]),
            ),
            AcpTextContentBlock(type="text", text="hello"),
        ],
    )

    assert _echoed_prompts(client) == ["hello"]
