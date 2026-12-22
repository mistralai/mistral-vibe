from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

from acp import RequestError, RequestPermissionResponse
from acp.schema import PermissionOption, ToolCallUpdate
from pydantic import BaseModel, ValidationError
import pytest

from tests.stubs.fake_client import FakeClient
from vibe.acp.agent import VibeAcpAgent
from vibe.acp.session import AcpSession
from vibe.app_server.client import AppServerConnectionClosed
from vibe.app_server.events import AppServerEvent, CallbackRequested, HistoryEntryAdded
from vibe.app_server.models import (
    ApprovalCallbackDetail,
    EffectCallDisplay,
    OpenCallbackState,
    PublicCallbackEntry,
    PublicEntryGenerationStatus,
    PublicMessageEntry,
    ShellEffectDetail,
    ShellEffectInput,
    TextContentBlock,
)
from vibe.app_server.protocol import (
    AppServerResponseError,
    ProtocolError,
    ProtocolErrorCode,
)
from vibe.app_server.session import AppServerSession


class _FailingClient(FakeClient):
    def __init__(self, error: Exception, permission_error: Exception) -> None:
        super().__init__()
        self._error = error
        self._permission_error = permission_error
        self._failed = False

    async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
        if not self._failed:
            self._failed = True
            raise self._error
        await super().session_update(session_id, update, **kwargs)

    async def request_permission(
        self,
        session_id: str,
        tool_call: ToolCallUpdate,
        options: list[PermissionOption],
        **kwargs: Any,
    ) -> RequestPermissionResponse:
        raise self._permission_error


def _answer(entry_id: str, text: str) -> HistoryEntryAdded:
    return HistoryEntryAdded(
        PublicMessageEntry(
            id=entry_id,
            session_id="session",
            turn_id="turn-1",
            created_at=1,
            updated_at=1,
            generation_status=PublicEntryGenerationStatus.COMPLETED,
            role="assistant",
            content=[TextContentBlock(text=text)],
        )
    )


def _approval() -> PublicCallbackEntry:
    return PublicCallbackEntry(
        id="callback:approval-1",
        session_id="session",
        turn_id="turn-1",
        callback_id="approval-1",
        title="bash",
        generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
        created_at=1,
        updated_at=1,
        detail=ApprovalCallbackDetail(
            effect=ShellEffectDetail(
                tool_name="bash",
                input=ShellEffectInput(command="ls"),
                display=EffectCallDisplay(summary="bash: ls", status_text="Running"),
            ),
            related_entry_id="effect-1",
        ),
        state=OpenCallbackState(),
    )


def _agent(
    *events: AppServerEvent,
    end_with: Exception | None = None,
    update_error: Exception | None = None,
    permission_error: Exception | None = None,
) -> tuple[VibeAcpAgent, AcpSession, FakeClient]:
    async def stream() -> AsyncIterator[AppServerEvent]:
        for event in events:
            yield event
        if end_with is not None:
            raise end_with

    app_server = MagicMock(spec=AppServerSession)
    app_server.session_id = "session"
    app_server.events = stream
    app_server.deny_callback = AsyncMock()
    session = AcpSession(
        session_id="session",
        app_server=cast(AppServerSession, app_server),
        cwd=Path.cwd(),
        commands=MagicMock(),
    )
    agent = VibeAcpAgent()
    client = _FailingClient(
        update_error or RuntimeError("editor rejected the update"),
        permission_error or RequestError.internal_error({"details": "editor failed"}),
    )
    agent.client = client
    agent.sessions[session.id] = session
    return agent, session, client


def _forwarded_texts(client: FakeClient) -> list[str]:
    return [
        notification.update.content.text
        for notification in client._session_updates
        if notification.update.session_update == "agent_message_chunk"
    ]


def _boundaries(sentry_events: list[dict[str, Any]]) -> list[str | None]:
    return [event["tags"].get("vibe_boundary") for event in sentry_events]


@pytest.mark.asyncio
async def test_events_after_one_that_fails_to_forward_still_reach_the_editor(
    sentry_events: list[dict[str, Any]],
) -> None:
    agent, session, client = _agent(_answer("a", "first"), _answer("b", "second"))

    await agent._forward_unsolicited_events(session)

    assert _forwarded_texts(client) == ["second"]
    assert _boundaries(sentry_events) == ["acp_unsolicited_event"]


@pytest.mark.asyncio
async def test_an_event_stream_that_breaks_is_reported(
    sentry_events: list[dict[str, Any]],
) -> None:
    agent, session, _client = _agent(end_with=RuntimeError("stream broke"))

    await agent._forward_unsolicited_events(session)

    assert _boundaries(sentry_events) == ["acp_unsolicited_events"]


@pytest.mark.asyncio
async def test_an_event_stream_failing_on_a_read_only_disk_is_reported(
    sentry_events: list[dict[str, Any]],
) -> None:
    error = AppServerResponseError(
        ProtocolError(
            code=ProtocolErrorCode.INTERNAL_ERROR,
            message="[Errno 30] Read-only file system: '/home/me/.vibe/.registry'",
        )
    )
    agent, session, _client = _agent(end_with=error)

    await agent._forward_unsolicited_events(session)

    assert _boundaries(sentry_events) == ["acp_unsolicited_events"]
    assert sentry_events[0]["fingerprint"] == [
        "acp-read-only-disk",
        "acp_unsolicited_events",
    ]


class _Update(BaseModel):
    session_id: str


def _invalid_update() -> ValidationError:
    try:
        _Update.model_validate({})
    except ValidationError as error:
        return error
    raise AssertionError("expected a ValidationError")


_EXPECTED_FAILURES = [
    ConnectionError("Connection closed"),
    AppServerConnectionClosed("App server client closed"),
    AppServerResponseError(
        ProtocolError(
            code=ProtocolErrorCode.INTERNAL_ERROR,
            message="[Errno 28] No space left on device",
        )
    ),
    RequestError.internal_error({"details": "editor failed"}),
    _invalid_update(),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", _EXPECTED_FAILURES, ids=lambda e: type(e).__name__)
async def test_an_expected_forwarding_failure_is_not_reported(
    sentry_events: list[dict[str, Any]], error: Exception
) -> None:
    agent, session, client = _agent(
        _answer("a", "first"), _answer("b", "second"), update_error=error
    )

    await agent._forward_unsolicited_events(session)

    assert _forwarded_texts(client) == ["second"]
    assert sentry_events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("error", _EXPECTED_FAILURES, ids=lambda e: type(e).__name__)
async def test_an_expected_event_stream_failure_is_not_reported(
    sentry_events: list[dict[str, Any]], error: Exception
) -> None:
    agent, session, _client = _agent(end_with=error)

    await agent._forward_unsolicited_events(session)

    assert sentry_events == []


@pytest.mark.asyncio
async def test_an_approval_the_editor_fails_to_answer_is_denied(
    sentry_events: list[dict[str, Any]],
) -> None:
    callback = _approval()
    agent, session, _client = _agent(CallbackRequested(callback))

    await agent._forward_unsolicited_events(session)

    cast(AsyncMock, session.app_server.deny_callback).assert_awaited_once_with(callback)
    assert sentry_events == []


@pytest.mark.asyncio
async def test_an_approval_open_when_the_editor_disconnects_is_not_denied(
    sentry_events: list[dict[str, Any]],
) -> None:
    agent, session, _client = _agent(
        CallbackRequested(_approval()),
        permission_error=ConnectionError("Connection closed"),
    )

    await agent._forward_unsolicited_events(session)

    cast(AsyncMock, session.app_server.deny_callback).assert_not_awaited()
    assert sentry_events == []


@pytest.mark.asyncio
async def test_events_after_an_approval_that_cannot_be_denied_still_reach_the_editor(
    sentry_events: list[dict[str, Any]],
) -> None:
    agent, session, client = _agent(
        CallbackRequested(_approval()),
        _answer("a", "first"),
        _answer("b", "second"),
        update_error=ConnectionError("Connection closed"),
    )
    cast(
        AsyncMock, session.app_server.deny_callback
    ).side_effect = AppServerConnectionClosed("App server client closed")

    await agent._forward_unsolicited_events(session)

    assert _forwarded_texts(client) == ["second"]
    assert sentry_events == []
