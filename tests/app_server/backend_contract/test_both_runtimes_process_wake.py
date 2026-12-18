"""A background process that ends while the session is idle wakes it, on a local
and on a target Session.
"""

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
from vibe.app_server._runtime_host import stored_runtime_type
from vibe.app_server.models import PublicMessageEntry
from vibe.app_server.protocol import ClientCapabilities, SessionOptions
from vibe.app_server.session import AppServerSession
from vibe.core.telemetry.types import LaunchContext

pytestmark = [
    pytest.mark.one_path,
    pytest.mark.asyncio,
    pytest.mark.usefixtures("backend_contract_persistent_config"),
]

_OPT_IN = "VIBE_EXPERIMENTAL_TARGET_RUNTIME"
_COMMAND = "sleep 1; exit 3"
_WOKEN = "Woken."


@pytest.fixture(params=["local", "target"])
def runtime(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    if request.param == "target":
        monkeypatch.setenv(_OPT_IN, "true")
    else:
        monkeypatch.delenv(_OPT_IN, raising=False)
    monkeypatch.setenv("VIBE_WAKE_ON_PROCESS_END", "true")
    return request.param


class _FinalReply:
    def __init__(self) -> None:
        self.held = False
        self.started = asyncio.Event()
        self.release = asyncio.Event()


@pytest.fixture
def final_reply() -> _FinalReply:
    return _FinalReply()


@pytest_asyncio.fixture
async def opened(
    runtime: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    final_reply: _FinalReply,
    tmp_path: Path,
    process_services: ProcessServices,
    opened_backends: list[Any],
) -> AsyncIterator[tuple[BackendContractConnection, AppServerSession]]:
    def respond(request: httpx.Request) -> httpx.Response:
        messages = json.loads(request.content).get("messages", [])
        if messages[-1].get("role") == "tool" and final_reply.held:
            return backend_contract_gated_mistral_response(
                "Done.", started=final_reply.started, release=final_reply.release
            )
        if messages[-1].get("role") == "tool":
            return backend_contract_mistral_response("Done.")
        if "failed, exit code 3" in json.dumps(messages) or (
            final_reply.held and "Done." in json.dumps(messages)
        ):
            return backend_contract_mistral_response(_WOKEN)
        code = (
            "async function main() { return "
            f"tools.process.start({{command: {json.dumps(_COMMAND)}}}); }}"
        )
        return backend_contract_mistral_response(
            "",
            tool_calls=[
                {
                    "id": "call_1",
                    "index": 0,
                    "function": {
                        "name": "run_typescript",
                        "arguments": json.dumps({"code": code}),
                    },
                }
            ],
        )

    target_model.mock(side_effect=respond)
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


async def _history(
    connection: BackendContractConnection, session_id: str
) -> list[PublicMessageEntry]:
    return [
        entry
        for entry in (await read_session(connection.client, session_id)).state.history
        or []
        if isinstance(entry, PublicMessageEntry)
    ]


async def test_a_process_that_ends_after_the_turn_wakes_the_session_once(
    opened: tuple[BackendContractConnection, AppServerSession],
    opened_backends: list[Any],
    runtime: str,
) -> None:
    """*Prepare*: A Desktop session with process wake-ups on.
    *Do*: Its turn starts a process in the background and ends; the process
        exits with code 3 a second later.
    *Assert*: The session starts one turn on its own, from a message the harness
        wrote with the process display marker, and the model answers it.
    """
    # Prepare
    connection, session = opened

    # Do
    _ = [event async for event in session.act("run the build in the background")]
    async with asyncio.timeout(15):
        while not any(
            entry.role == "assistant" and entry.text == _WOKEN
            for entry in await _history(connection, session.session_id)
        ):
            await asyncio.sleep(0.05)
    history = await _history(connection, session.session_id)

    # Assert
    assert await stored_runtime_type(Path(opened_backends[0]._session_dir())) == runtime
    [entry] = [e for e in history if e.user_display_content is not None]
    assert entry.user_display_content is not None
    [marker] = entry.user_display_content.content
    assert marker["type"] == "vibe.subscription_event"
    assert str(marker["externalKey"]).startswith("process:")
    processes = marker["processes"]
    assert isinstance(processes, list)
    assert len(processes) == 1
    assert isinstance(processes[0], dict)
    assert processes[0]["status"] == "failed"
    assert processes[0]["exitCode"] == 3
    assert "failed, exit code 3 (process " in entry.text


async def test_a_process_that_ends_while_the_final_reply_streams_wakes_nothing_more(
    opened: tuple[BackendContractConnection, AppServerSession], final_reply: _FinalReply
) -> None:
    """*Prepare*: A Desktop session with process wake-ups on, whose model holds
        the turn's final reply.
    *Do*: The turn starts a process in the background; the process exits with
        code 3 while the final reply is held, then the reply arrives.
    *Assert*: The model answers the process end in that same turn, and the
        session starts no turn on its own.
    """
    # Prepare
    connection, session = opened
    final_reply.held = True

    # Do
    turn = asyncio.ensure_future(_drain(session.act("run the build in the background")))
    async with asyncio.timeout(15):
        await final_reply.started.wait()
        while not any(
            process.status in {"completed", "failed"}
            for process in (
                await read_session(connection.client, session.session_id)
            ).state.background_processes
        ):
            await asyncio.sleep(0.05)
    await asyncio.sleep(0.5)
    final_reply.release.set()
    async with asyncio.timeout(15):
        await turn
    await asyncio.sleep(1.5)
    history = await _history(connection, session.session_id)

    # Assert
    assert [e.text for e in history if e.role == "assistant"].count(_WOKEN) == 1
    assert [e for e in history if e.user_display_content is not None] == []


async def _drain(events: AsyncIterator[object]) -> None:
    async for _ in events:
        pass
