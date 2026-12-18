from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
import errno
import json
import logging
from pathlib import Path
import socket
from typing import Any, cast
from unittest.mock import AsyncMock

from acp import RequestError
from acp.agent.connection import AgentSideConnection
from acp.schema import Implementation, TextContentBlock
from anyio import BrokenResourceError
from pydantic import BaseModel, ValidationError
import pytest

from tests.acp.test_authenticate import build_mistral_provider
from tests.acp.test_prompt_usage_limit import (
    _agent_failing_with as _agent_whose_turn_fails,
)
from tests.acp.test_session import _make_session
from tests.stubs.fake_client import FakeClient
from vibe.acp.agent import VibeAcpAgent
from vibe.acp.exceptions import (
    INVALID_PARAMS,
    InternalError,
    InvalidRequestError,
    UsageLimitError,
)
from vibe.app_server._background_worker import BackgroundWorkerDiedError
from vibe.app_server.events import AppServerEvent
from vibe.app_server.local import LocalHarnessOptions
from vibe.app_server.models import (
    AccountStatus,
    AccountView,
    PublicError,
    TurnErrorCode,
)
from vibe.app_server.protocol import (
    AppServerResponseError,
    ProtocolError,
    ProtocolErrorCode,
)
from vibe.app_server.session import AppServerSession
from vibe.core.utils.remote_cache import RemoteFetchFailedError
from vibe.observability.sentry import capture_sentry_exception
from vibe.setup.auth.onboarding_context import OnboardingContext


async def _onboarding_context() -> OnboardingContext:
    return OnboardingContext(provider=build_mistral_provider())


def _agent_failing_with(error: Exception) -> VibeAcpAgent:
    async def start_session(options: LocalHarnessOptions) -> AppServerSession:
        raise error

    agent = VibeAcpAgent(
        session_starter=start_session, onboarding_context_loader=_onboarding_context
    )
    client = FakeClient()
    agent.on_connect(client)
    client.on_connect(agent)
    return agent


def _tags(events: list[dict[str, Any]], *keys: str) -> list[dict[str, str]]:
    return [{key: event["tags"].get(key) for key in keys} for event in events]


@pytest.mark.asyncio
async def test_crash_reports_name_the_editor_from_initialize(
    sentry_events: list[dict[str, Any]], tmp_path: Path
) -> None:
    agent = _agent_failing_with(RuntimeError("boom"))
    try:
        await agent.initialize(
            protocol_version=1,
            client_info=Implementation(name="zed", version="0.201.0"),
        )
        with pytest.raises(RuntimeError):
            await agent.new_session(cwd=str(tmp_path), mcp_servers=[])
    finally:
        await agent.close()

    assert _tags(sentry_events, "client_name", "client_version") == [
        {"client_name": "zed", "client_version": "0.201.0"}
    ]


@pytest.mark.asyncio
async def test_crash_reports_keep_vibe_acp_when_the_editor_sends_no_info(
    sentry_events: list[dict[str, Any]], tmp_path: Path
) -> None:
    agent = _agent_failing_with(RuntimeError("boom"))
    try:
        await agent.initialize(protocol_version=1)
        with pytest.raises(RuntimeError):
            await agent.new_session(cwd=str(tmp_path), mcp_servers=[])
    finally:
        await agent.close()

    assert _tags(sentry_events, "client_name", "client_version") == [
        {"client_name": "vibe_acp", "client_version": "1.0.0"}
    ]


def _new_session(agent: VibeAcpAgent, cwd: str) -> Awaitable[Any]:
    return agent.new_session(cwd=cwd, mcp_servers=[])


def _load_session(agent: VibeAcpAgent, cwd: str) -> Awaitable[Any]:
    return agent.load_session(cwd=cwd, session_id="missing", mcp_servers=[])


def _resume_session(agent: VibeAcpAgent, cwd: str) -> Awaitable[Any]:
    return agent.resume_session(session_id="missing", cwd=cwd, mcp_servers=[])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("request_handler", "acp_method"),
    [
        (_new_session, "session/new"),
        (_load_session, "session/load"),
        (_resume_session, "session/resume"),
    ],
)
async def test_an_unexpected_request_failure_is_reported_with_its_method(
    sentry_events: list[dict[str, Any]],
    tmp_path: Path,
    request_handler: Callable[[VibeAcpAgent, str], Awaitable[Any]],
    acp_method: str,
) -> None:
    agent = _agent_failing_with(RuntimeError("boom"))
    try:
        with pytest.raises(RuntimeError):
            await request_handler(agent, str(tmp_path))
    finally:
        await agent.close()

    assert _tags(sentry_events, "vibe_boundary", "acp_method", "fatal") == [
        {
            "vibe_boundary": "acp_request_handler",
            "acp_method": acp_method,
            "fatal": "false",
        }
    ]


@pytest.mark.asyncio
async def test_expected_acp_errors_are_not_reported(
    sentry_events: list[dict[str, Any]], tmp_path: Path
) -> None:
    agent = _agent_failing_with(
        AppServerResponseError(
            ProtocolError(code=ProtocolErrorCode.INVALID_PARAMS, message="bad cwd")
        )
    )
    try:
        with pytest.raises(Exception, match="bad cwd"):
            await agent.new_session(cwd=str(tmp_path), mcp_servers=[])
        with pytest.raises(Exception, match="missing"):
            await agent.set_session_mode(session_id="missing", mode_id="default")
    finally:
        await agent.close()

    assert sentry_events == []


@pytest.mark.asyncio
async def test_a_request_crash_over_the_acp_connection_is_reported_once(
    sentry_events: list[dict[str, Any]], tmp_path: Path
) -> None:
    async def start_session(options: LocalHarnessOptions) -> AppServerSession:
        raise RuntimeError("boom")

    agent = VibeAcpAgent(
        session_starter=start_session, onboarding_context_loader=_onboarding_context
    )
    peer_socket, agent_socket = socket.socketpair()
    peer_reader, peer_writer = await asyncio.open_connection(sock=peer_socket)
    agent_reader, agent_writer = await asyncio.open_connection(sock=agent_socket)
    connection = AgentSideConnection(lambda _client: agent, agent_writer, agent_reader)
    try:
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "session/new",
            "params": {"cwd": str(tmp_path), "mcpServers": []},
        }
        peer_writer.write(json.dumps(request).encode() + b"\n")
        await peer_writer.drain()
        response = json.loads(await asyncio.wait_for(peer_reader.readline(), 5))
    finally:
        await connection.close()
        await agent.close()
        peer_writer.close()

    assert "error" in response
    assert _tags(sentry_events, "vibe_boundary", "acp_method") == [
        {"vibe_boundary": "acp_request_handler", "acp_method": "session/new"}
    ]


async def _prompt_failing_with(error: PublicError) -> RequestError:
    account = AccountView(status=AccountStatus.READY)
    agent, session = _agent_whose_turn_fails(error, AsyncMock(return_value=account))
    with pytest.raises(RequestError) as raised:
        await agent.prompt(session.id, [TextContentBlock(type="text", text="hi")])
    return raised.value


@pytest.mark.asyncio
async def test_an_unmapped_turn_failure_is_reported_once_and_answered_as_internal(
    sentry_events: list[dict[str, Any]],
) -> None:
    reply = await _prompt_failing_with(
        PublicError(code=TurnErrorCode.BACKEND_ERROR, message="502 Bad Gateway")
    )

    assert isinstance(reply, InternalError)
    assert len(sentry_events) == 1
    assert _tags(
        sentry_events, "vibe_boundary", "acp_method", "turn_error_code", "fatal"
    ) == [
        {
            "vibe_boundary": "acp_turn",
            "acp_method": "session/prompt",
            "turn_error_code": "backend_error",
            "fatal": "false",
        }
    ]
    assert sentry_events[0]["fingerprint"] == ["acp-turn-internal", "backend_error"]


@pytest.mark.asyncio
async def test_a_mapped_turn_failure_is_not_reported(
    sentry_events: list[dict[str, Any]],
) -> None:
    reply = await _prompt_failing_with(
        PublicError(code=TurnErrorCode.USAGE_LIMIT, message="Payment required")
    )

    assert isinstance(reply, UsageLimitError)
    assert sentry_events == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "exception_type"),
    [
        ("[Errno -3] Temporary failure in name resolution", "ConnectError"),
        ("All connection attempts failed", "ConnectError"),
        (
            "Timed out connecting to the model provider (ConnectTimeout).",
            "ConnectTimeout",
        ),
        ("The model request failed (ReadError).", "ReadError"),
    ],
)
async def test_a_turn_that_cannot_reach_the_model_api_is_answered_but_not_reported(
    sentry_events: list[dict[str, Any]], message: str, exception_type: str
) -> None:
    reply = await _prompt_failing_with(
        PublicError(
            code=TurnErrorCode.BACKEND_ERROR,
            message=message,
            details={"provider": "mistral", "exceptionType": exception_type},
        )
    )

    assert isinstance(reply, InternalError)
    assert str(reply) == message
    assert sentry_events == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "details",
    [
        {"exceptionType": "HTTPStatusError", "httpStatus": 504},
        {"exceptionType": "RemoteProtocolError"},
        {"exceptionType": "ReadTimeout"},
    ],
)
async def test_a_turn_failing_on_the_backend_is_still_reported(
    sentry_events: list[dict[str, Any]], details: dict[str, Any]
) -> None:
    await _prompt_failing_with(
        PublicError(code=TurnErrorCode.BACKEND_ERROR, message="failed", details=details)
    )

    assert len(sentry_events) == 1


async def _prompt_refused_with(error: ProtocolError, stage: str) -> Exception:
    account = AccountView(status=AccountStatus.READY)
    agent, session = _agent_whose_turn_fails(
        PublicError(message="unused"), AsyncMock(return_value=account)
    )

    async def act(*_args: Any, **_kwargs: Any) -> AsyncIterator[AppServerEvent]:
        raise AppServerResponseError(error)
        yield

    if stage == "prepare":
        del cast(Any, agent)._prepare_turn_input
        workspace = cast(Any, session.app_server).resources.workspace
        workspace.prepare_prompt = AsyncMock(side_effect=AppServerResponseError(error))
    else:
        cast(Any, session.app_server).act = act
    with pytest.raises(Exception) as raised:
        await agent.prompt(session.id, [TextContentBlock(type="text", text="hi")])
    return raised.value


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["prepare", "turn"])
@pytest.mark.parametrize(
    "message",
    [
        "Too many file mentions: 8 maximum",
        "Too many image attachments (got 9, max 8).",
        "Failed to attach file @notes.md: [Errno 13] Permission denied",
        "Failed to attach image @shot.png: cannot identify image file",
    ],
)
async def test_a_prompt_refused_for_its_user_input_is_answered_as_invalid_params(
    sentry_events: list[dict[str, Any]], message: str, stage: str
) -> None:
    reply = await _prompt_refused_with(
        ProtocolError(code=ProtocolErrorCode.INVALID_PARAMS, message=message), stage
    )

    assert isinstance(reply, InvalidRequestError)
    assert str(reply) == message
    assert sentry_events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["prepare", "turn"])
@pytest.mark.parametrize(
    ("message", "data"),
    [
        (
            "Invalid request parameters",
            {"errorCount": 1, "issues": [{"path": ["text"], "message": "missing"}]},
        ),
        ("Client plugins require tools/call", None),
        ("Too many file mentions: 8 maximum", {"kind": "unexpected"}),
    ],
)
async def test_a_prompt_refused_for_params_vibe_acp_built_is_still_reported(
    sentry_events: list[dict[str, Any]],
    message: str,
    data: dict[str, Any] | None,
    stage: str,
) -> None:
    reply = await _prompt_refused_with(
        ProtocolError(
            code=ProtocolErrorCode.INVALID_PARAMS, message=message, data=data
        ),
        stage,
    )

    assert not isinstance(reply, InvalidRequestError)
    assert _tags(sentry_events, "vibe_boundary", "acp_method") == [
        {"vibe_boundary": "acp_request_handler", "acp_method": "session/prompt"}
    ]


def _load_session_without_id(agent: VibeAcpAgent, cwd: str) -> Awaitable[Any]:
    return agent.load_session(cwd=cwd, session_id="", mcp_servers=[])


def _resume_session_without_id(agent: VibeAcpAgent, cwd: str) -> Awaitable[Any]:
    return agent.resume_session(session_id="", cwd=cwd, mcp_servers=[])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "request_handler", [_load_session_without_id, _resume_session_without_id]
)
async def test_opening_a_session_without_its_id_is_answered_as_invalid_params(
    sentry_events: list[dict[str, Any]],
    tmp_path: Path,
    request_handler: Callable[[VibeAcpAgent, str], Awaitable[Any]],
) -> None:
    agent = _agent_failing_with(RuntimeError("boom"))
    try:
        with pytest.raises(RequestError) as raised:
            await request_handler(agent, str(tmp_path))
    finally:
        await agent.close()

    assert raised.value.code == INVALID_PARAMS
    assert sentry_events == []


def _log_exception(
    error: Exception, message: str = "Failed to sync registry skills"
) -> None:
    try:
        raise error
    except Exception:
        logging.getLogger("vibe").exception(message)


@pytest.mark.parametrize(
    ("message", "reported"),
    [
        ("Unhandled error while handling request method=session/new", 0),
        ("Unhandled error while handling notification method=session/cancel", 1),
    ],
)
def test_the_sdk_log_of_a_request_crash_is_not_reported_twice(
    sentry_events: list[dict[str, Any]], message: str, reported: int
) -> None:
    _log_exception(RuntimeError("boom"), message)

    assert len(sentry_events) == reported


@pytest.mark.parametrize(
    ("exit_code", "reported"),
    [(-15, 0), (-2, 0), (-9, 0), (-1, 0), (-11, 1), (-6, 1), (1, 1)],
)
def test_a_background_worker_is_reported_only_when_it_dies_on_its_own(
    sentry_events: list[dict[str, Any]], exit_code: int, reported: int
) -> None:
    _log_exception(BackgroundWorkerDiedError(exit_code))

    assert len(sentry_events) == reported


def test_an_mcp_server_printing_a_non_json_line_is_not_reported(
    sentry_events: list[dict[str, Any]],
) -> None:
    _log_exception(
        ValueError("Invalid JSON: expected value at line 1 column 1"),
        "Failed to parse JSONRPC message from server",
    )

    assert sentry_events == []


def test_a_logged_request_error_is_not_reported(
    sentry_events: list[dict[str, Any]],
) -> None:
    _log_exception(RequestError.internal_error({"details": "bad cwd"}))

    assert sentry_events == []


@pytest.mark.asyncio
async def test_a_background_task_cut_off_by_the_editor_disconnecting_is_not_reported(
    sentry_events: list[dict[str, Any]],
) -> None:
    session = _make_session()

    async def notify_closed_client() -> None:
        raise ConnectionError("Connection closed")

    task = session.spawn(notify_closed_client())
    assert task is not None
    await asyncio.gather(task, return_exceptions=True)

    assert sentry_events == []


def test_an_mcp_stream_torn_down_mid_sse_message_is_not_reported(
    sentry_events: list[dict[str, Any]],
) -> None:
    _log_exception(BrokenResourceError(), "Error parsing SSE message")

    assert sentry_events == []


class _McpNotification(BaseModel):
    connection_id: str


def _invalid_client_input() -> ValidationError:
    try:
        _McpNotification.model_validate({"serverId": "tck-acp-1"})
    except ValidationError as error:
        return error
    raise AssertionError("expected a ValidationError")


@pytest.mark.parametrize(
    ("message", "reported"),
    [
        ("Unhandled error while handling notification method=mcp/message", 0),
        ("Failed to sync registry skills", 1),
    ],
)
def test_only_the_sdk_log_of_an_invalid_editor_notification_is_not_reported(
    sentry_events: list[dict[str, Any]], message: str, reported: int
) -> None:
    _log_exception(_invalid_client_input(), message)

    assert len(sentry_events) == reported


@pytest.mark.asyncio
async def test_the_editor_disconnecting_during_session_load_is_not_reported(
    sentry_events: list[dict[str, Any]], tmp_path: Path
) -> None:
    agent = _agent_failing_with(ConnectionError("Connection closed"))
    try:
        with pytest.raises(ConnectionError):
            await _load_session(agent, str(tmp_path))
    finally:
        await agent.close()

    assert sentry_events == []


def _shutdown_failure(*errors: Exception) -> ExceptionGroup[Exception]:
    return ExceptionGroup("Failed to shut down session adapters", list(errors))


@pytest.mark.parametrize(
    ("error", "reported"),
    [
        (_shutdown_failure(OSError(errno.ENOSPC, "No space left on device")), 0),
        (_shutdown_failure(OSError(errno.EROFS, "Read-only file system")), 0),
        (
            _shutdown_failure(
                OSError(errno.ENOSPC, "No space left on device"), RuntimeError("boom")
            ),
            1,
        ),
    ],
)
def test_a_full_or_read_only_disk_inside_an_exception_group_is_not_reported(
    sentry_events: list[dict[str, Any]], error: Exception, reported: int
) -> None:
    _log_exception(error, "Unhandled error dispatching session/stop")

    assert len(sentry_events) == reported


def test_an_unreachable_remote_config_is_not_reported(
    sentry_events: list[dict[str, Any]],
) -> None:
    _log_exception(
        RemoteFetchFailedError(RuntimeError("GrowthBook eval failed")),
        "RemoteFetchFailedError exception in shielded future",
    )

    assert sentry_events == []


def _loop_stopped_by_an_interrupt() -> RuntimeError:
    try:
        try:
            raise KeyboardInterrupt
        except KeyboardInterrupt:
            raise RuntimeError("Event loop stopped before Future completed.")
    except RuntimeError as error:
        return error


@pytest.mark.parametrize(
    ("error", "reported"),
    [
        (_loop_stopped_by_an_interrupt(), 0),
        (
            BaseExceptionGroup(
                "Failed to close the harness process",
                [KeyboardInterrupt(), asyncio.CancelledError()],
            ),
            0,
        ),
        (
            BaseExceptionGroup(
                "Failed to close the harness process",
                [asyncio.CancelledError(), RuntimeError("boom")],
            ),
            1,
        ),
        (RuntimeError("Event loop stopped before Future completed."), 1),
    ],
)
def test_a_shutdown_interrupted_by_a_signal_is_not_reported(
    sentry_events: list[dict[str, Any]], error: BaseException, reported: int
) -> None:
    capture_sentry_exception(error, fatal=True)

    assert len(sentry_events) == reported
