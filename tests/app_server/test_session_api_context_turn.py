"""A Turn Vibe starts from context alone, on a target Session."""

from __future__ import annotations

from functools import partial
from typing import Any, ClassVar, cast

import pytest

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    TextContentBlock as ApiTextContentBlock,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    ContextMessage,
    MessageSendParams,
    MessageSendResponse,
)
from mistralai_vibe_local_harness.vibe import (
    HarnessSessionError,
    HarnessTurnConflictError,
)
from vibe.app_server._context_turn import ContextTurnStartParams
from vibe.app_server._session_api_commands import SessionApiCommands
from vibe.app_server._target_session_errors import target_refusals
from vibe.app_server._target_session_transport import SessionTurnActiveError
from vibe.app_server.models import TextContentBlock


class _Transport:
    def __init__(
        self, send: MessageSendResponse, refusal: Exception | None = None
    ) -> None:
        self.send = send
        self.refusal = refusal
        self.sent: list[MessageSendParams] = []

    async def open(self) -> None:
        pass

    async def send_context_turn(self, params: MessageSendParams) -> MessageSendResponse:
        if self.refusal is not None:
            raise self.refusal
        self.sent.append(params)
        return self.send


class _Session:
    session_id = "s1"
    image_source_roots: ClassVar[list[object]] = []

    async def push_mcp_capabilities(self) -> None:
        pass

    async def push_connector_capabilities(self) -> None:
        pass


def _commands(transport: _Transport) -> SessionApiCommands:
    return SessionApiCommands(
        cast(Any, _Session()),
        transport=cast(Any, transport),
        on_target=True,
        refusals=partial(target_refusals, "s1"),
    )


def _event() -> ContextTurnStartParams:
    return ContextTurnStartParams(
        session_id="s1", message=[TextContentBlock(text="A CI check failed")]
    )


def _texts(params: MessageSendParams) -> list[str]:
    return [
        block.text
        for message in params.context_messages
        for block in message.content
        if isinstance(block, ApiTextContentBlock)
    ]


@pytest.mark.asyncio
async def test_the_event_starts_the_turn_as_context_only() -> None:
    transport = _Transport(MessageSendResponse(turn_id="t1", steered=False))

    started = await _commands(transport).start_turn(_event())

    assert started.response.id == "t1"
    [sent] = transport.sent
    assert sent.message is None
    assert _texts(sent) == ["A CI check failed"]


@pytest.mark.asyncio
async def test_context_already_pending_goes_before_the_event() -> None:
    transport = _Transport(MessageSendResponse(turn_id="t1", steered=False))
    pending = ContextMessage(content=[ApiTextContentBlock(text="A note")])

    await _commands(transport).start_turn(_event().with_context_messages((pending,)))

    [sent] = transport.sent
    assert _texts(sent) == ["A note", "A CI check failed"]


@pytest.mark.asyncio
async def test_a_session_that_started_no_turn_refuses_the_event() -> None:
    transport = _Transport(MessageSendResponse())

    with pytest.raises(HarnessSessionError):
        await _commands(transport).start_turn(_event())


@pytest.mark.asyncio
async def test_a_running_turn_refuses_the_event_as_a_turn_conflict() -> None:
    transport = _Transport(
        MessageSendResponse(),
        SessionTurnActiveError("The Session runs a Turn", active_turn_id="t0"),
    )

    with pytest.raises(HarnessTurnConflictError) as refused:
        await _commands(transport).start_turn(_event())

    assert refused.value.details == {"active_turn_id": "t0"}
