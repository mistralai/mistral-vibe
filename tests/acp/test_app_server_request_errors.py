from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

from acp import RequestError
from pydantic import JsonValue
import pytest

from tests.acp.conftest import _create_acp_agent
from vibe.acp.agent import VibeAcpAgent
from vibe.app_server.host import AppServerHost
from vibe.app_server.protocol import (
    AppServerResponseError,
    ProtocolError,
    ProtocolErrorCode,
)

_DENIED_PATH = r"C:\Users\me\.vibe\unified"
_VIBE_HOME = r"C:\Users\me\.vibe"


def _agent_whose_host_fails(error: ProtocolError) -> VibeAcpAgent:
    agent = _create_acp_agent()
    host = MagicMock(spec=AppServerHost)
    host.list_sessions = AsyncMock(side_effect=AppServerResponseError(error))
    host.read_config_schema = AsyncMock(side_effect=AppServerResponseError(error))
    host.close = AsyncMock()
    cast(Any, agent)._passive_host = host
    return agent


def _list_sessions(agent: VibeAcpAgent) -> Awaitable[Any]:
    return agent.list_sessions()


def _read_config_schema(agent: VibeAcpAgent) -> Awaitable[Any]:
    return agent.ext_method("config/schema", {})


@pytest.mark.asyncio
@pytest.mark.parametrize("request_handler", [_list_sessions, _read_config_schema])
async def test_a_denied_vibe_home_tells_the_user_to_fix_the_folder_permissions(
    sentry_events: list[dict[str, Any]],
    request_handler: Callable[[VibeAcpAgent], Awaitable[Any]],
) -> None:
    agent = _agent_whose_host_fails(
        ProtocolError(
            code=ProtocolErrorCode.FORBIDDEN,
            message=f"Windows denies this account access to {_DENIED_PATH}",
            data={
                "harnessCode": "vibe_home_access_denied",
                "path": _DENIED_PATH,
                "vibeHome": _VIBE_HOME,
            },
        )
    )
    try:
        with pytest.raises(RequestError) as raised:
            await request_handler(agent)
    finally:
        await agent.close()

    assert raised.value.code == -31014
    assert "permissions" in str(raised.value)
    assert raised.value.data == {
        "reason": "vibe_home_access_denied",
        "path": _DENIED_PATH,
        "vibeHome": _VIBE_HOME,
    }
    assert sentry_events == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("config", "problem"),
    [
        ('[tools.bash]\npermission = "deny"\n', "permission 'deny' is not one of"),
        ("this is = = not toml\n", "Expected '=' after a key"),
    ],
)
async def test_an_invalid_user_config_is_answered_as_a_configuration_error(
    sentry_events: list[dict[str, Any]], config_dir: Path, config: str, problem: str
) -> None:
    config_file = config_dir / "config.toml"
    config_file.write_text(
        config_file.read_text(encoding="utf-8") + config, encoding="utf-8"
    )
    agent = _create_acp_agent()
    try:
        with pytest.raises(RequestError) as raised:
            await agent.list_sessions()
    finally:
        await agent.close()

    assert raised.value.code == -31002
    assert str(raised.value).startswith("Cannot load the Vibe config.")
    assert problem in str(raised.value)
    assert sentry_events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("request_handler", [_list_sessions, _read_config_schema])
@pytest.mark.parametrize(
    ("data", "reported"),
    [
        ({"exceptionType": "MemoryError"}, 0),
        ({"harnessCode": "session_store_failed"}, 1),
        (None, 1),
    ],
)
async def test_only_an_app_server_crash_already_logged_there_is_not_reported_again(
    sentry_events: list[dict[str, Any]],
    request_handler: Callable[[VibeAcpAgent], Awaitable[Any]],
    data: JsonValue,
    reported: int,
) -> None:
    error = ProtocolError(code=ProtocolErrorCode.INTERNAL_ERROR, message="", data=data)
    agent = _agent_whose_host_fails(error)
    try:
        with pytest.raises(AppServerResponseError) as raised:
            await request_handler(agent)
    finally:
        await agent.close()

    assert raised.value.error == error
    assert len(sentry_events) == reported


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "fingerprints"),
    [
        ("[Errno 28] No space left on device", []),
        (
            "[Errno 30] Read-only file system: '/home/me/.vibe/.registry'",
            [["acp-read-only-disk", "session/list"]],
        ),
        (
            "[WinError 19] The media is write protected",
            [["acp-read-only-disk", "session/list"]],
        ),
    ],
)
async def test_an_app_server_crash_is_skipped_on_a_full_disk_and_grouped_on_a_read_only_one(
    sentry_events: list[dict[str, Any]], message: str, fingerprints: list[list[str]]
) -> None:
    error = ProtocolError(
        code=ProtocolErrorCode.INTERNAL_ERROR,
        message=message,
        data={"exceptionType": "OSError"},
    )
    agent = _agent_whose_host_fails(error)
    try:
        with pytest.raises(AppServerResponseError):
            await _list_sessions(agent)
    finally:
        await agent.close()

    assert [event["fingerprint"] for event in sentry_events] == fingerprints
