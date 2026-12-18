"""A background process that ends while the session is idle wakes it, on both paths."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
import respx

from tests.app_server.backend_contract.conftest import (
    BackendContractConnection,
    connect_backend_contract_host,
    read_session,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.models import PublicMessageEntry
from vibe.app_server.protocol import ClientCapabilities, SessionOptions
from vibe.app_server.session import AppServerSession
from vibe.core.telemetry.types import LaunchContext

pytestmark = [pytest.mark.both_paths, pytest.mark.asyncio]

_COMMAND = "sleep 1; false"
_WOKEN = "Woken."


@pytest.fixture(autouse=True)
def _wake_on_process_end(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIBE_WAKE_ON_PROCESS_END", "true")


def _run_typescript(
    respond: Callable[..., httpx.Response], call: str
) -> httpx.Response:
    return respond(
        "",
        tool_calls=[
            {
                "id": "call_1",
                "index": 0,
                "function": {
                    "name": "run_typescript",
                    "arguments": json.dumps({
                        "code": f"async function main() {{ return {call}; }}"
                    }),
                },
            }
        ],
    )


@pytest_asyncio.fixture
async def opened(
    started_by: str,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    process_services: ProcessServices,
    opened_backends: list[Any],
) -> AsyncIterator[tuple[BackendContractConnection, AppServerSession]]:
    def respond(request: httpx.Request) -> httpx.Response:
        messages = json.loads(request.content).get("messages", [])
        if messages[-1].get("role") == "tool":
            return backend_contract_mistral_response("Done.")
        if "failed, exit code 1" in json.dumps(messages):
            return backend_contract_mistral_response(_WOKEN)
        if started_by == "subagent" and "Start it for me" not in json.dumps(messages):
            return _run_typescript(
                backend_contract_mistral_response,
                "tools.agents.spawn({name: 'helper', instructions: 'Do as asked.', "
                "message: 'Start it for me'})",
            )
        return _run_typescript(
            backend_contract_mistral_response,
            f"tools.process.start({{command: {json.dumps(_COMMAND)}}})",
        )

    backend_contract_mistral_api.mock(side_effect=respond)
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(tmp_path), auto_approve=True),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    session = await connection.host.open_session()
    opened_backends[0]._launch_context = LaunchContext(
        agent_entrypoint="desktop",
        agent_version="0",
        client_name="vibe_desktop",
        client_version="0",
    )
    try:
        yield connection, session
    finally:
        await session.close()
        await connection.host.close()


async def _marked(
    connection: BackendContractConnection, session_id: str
) -> list[PublicMessageEntry]:
    return [
        entry
        for entry in (await read_session(connection.client, session_id)).state.history
        or []
        if isinstance(entry, PublicMessageEntry)
        and entry.user_display_content is not None
    ]


async def _answers(connection: BackendContractConnection, session_id: str) -> list[str]:
    return [
        entry.text
        for entry in (await read_session(connection.client, session_id)).state.history
        or []
        if isinstance(entry, PublicMessageEntry) and entry.role == "assistant"
    ]


@pytest.mark.parametrize("started_by", ["agent"])
async def test_a_process_that_fails_after_the_turn_wakes_the_session_once(
    opened: tuple[BackendContractConnection, AppServerSession],
) -> None:
    """*Prepare*: A Desktop session with process wake-ups on.
    *Do*: Its turn starts a process in the background and ends; the process
        fails a second later.
    *Assert*: The session starts one turn on its own, from a message the harness
        wrote with the process display marker and one line naming the process;
        the model answers it; nothing else wakes the session.
    """
    # Prepare
    connection, session = opened

    # Do
    _ = [event async for event in session.act("run the build in the background")]
    async with asyncio.timeout(15):
        while _WOKEN not in await _answers(connection, session.session_id):
            await asyncio.sleep(0.05)
    await asyncio.sleep(0.5)
    processes = (
        await read_session(connection.client, session.session_id)
    ).state.background_processes

    # Assert
    [process] = processes
    [entry] = await _marked(connection, session.session_id)
    assert (entry.source, entry.role) == ("harness", "user")
    assert entry.user_display_content is not None
    assert entry.user_display_content.content == [
        {
            "type": "vibe.subscription_event",
            "externalKey": f"process:{process.process_id}",
            "eventKind": "ended",
            "processes": [
                {
                    "processId": process.process_id,
                    "command": _COMMAND,
                    "status": "failed",
                    "exitCode": 1,
                }
            ],
        }
    ]
    assert (
        entry.text == f"{_COMMAND} failed, exit code 1 (process {process.process_id})"
    )
    assert (await _answers(connection, session.session_id)).count(_WOKEN) == 1


@pytest.mark.parametrize("started_by", ["subagent"])
async def test_a_process_a_subagent_started_wakes_nothing(
    opened: tuple[BackendContractConnection, AppServerSession],
) -> None:
    """*Prepare*: A Desktop session with process wake-ups on.
    *Do*: Its turn has a subagent start a process that fails a second later.
    *Assert*: The root session is not woken.
    """
    # Prepare
    connection, session = opened

    # Do
    _ = [event async for event in session.act("run the build in the background")]
    await asyncio.sleep(2.5)

    # Assert
    assert await _marked(connection, session.session_id) == []
