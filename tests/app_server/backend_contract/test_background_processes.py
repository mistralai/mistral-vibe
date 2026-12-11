"""A client lists, follows and stops the agent's background processes, on both paths."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Callable
import json
from pathlib import Path
import re

import httpx
import pytest
import pytest_asyncio
import respx

from tests.app_server.backend_contract.conftest import (
    BackendContractConnection,
    connect_backend_contract_host,
    read_session,
    refused,
    until_idle,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.models import (
    PublicBackgroundProcess,
    PublicEffectEntry,
    SubagentEffectDetail,
)
from vibe.app_server.protocol import (
    AppServerResponseError,
    BackgroundProcessOutputAvailableResponse,
    BackgroundProcessOutputParams,
    BackgroundProcessStopParams,
    BackgroundProcessStopResponse,
    ClientCapabilities,
    ProtocolError,
    ProtocolErrorCode,
    SessionOptions,
)

pytestmark = [pytest.mark.both_paths, pytest.mark.asyncio]

_COMMAND = "echo ready; sleep 30"

type Started = tuple[BackendContractConnection, str, PublicBackgroundProcess]


@pytest.fixture
def command() -> str:
    return _COMMAND


@pytest.fixture
def started_by() -> str:
    return "agent"


@pytest_asyncio.fixture
async def started(
    command: str,
    started_by: str,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    process_services: ProcessServices,
) -> AsyncIterator[Started]:
    """A process left running by a finished Turn: the Session it is in, and the process."""

    def respond(request: httpx.Request) -> httpx.Response:
        messages = json.dumps(json.loads(request.content).get("messages", []))
        if '"role": "tool"' in messages:
            return backend_contract_mistral_response("Done.")
        if started_by == "subagent" and "Start it for me" not in messages:
            return _run_typescript(
                backend_contract_mistral_response,
                "tools.agents.spawn({name: 'helper', instructions: 'Do as asked.', "
                "message: 'Start it for me'})",
            )
        return _run_typescript(
            backend_contract_mistral_response,
            f"tools.process.start({{command: {json.dumps(command)}}})",
        )

    backend_contract_mistral_api.mock(side_effect=respond)
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(tmp_path), auto_approve=True),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    session = await connection.host.open_session()
    try:
        _ = [event async for event in session.act("run the build in the background")]
        [session_id] = (
            [session.session_id]
            if started_by == "agent"
            else [
                entry.detail.child_session_id
                for entry in session.history
                if isinstance(entry, PublicEffectEntry)
                and isinstance(entry.detail, SubagentEffectDetail)
            ]
        )
        assert session_id is not None
        async with asyncio.timeout(10):
            while not (processes := await _processes(connection, session_id)):
                await asyncio.sleep(0.05)
        yield connection, session_id, processes[0]
    finally:
        await session.close()
        await connection.host.close()


def _run_typescript(
    respond: Callable[..., httpx.Response], call: str
) -> httpx.Response:
    code = f"async function main() {{ return {call}; }}"
    return respond(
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


async def _processes(
    connection: BackendContractConnection, session_id: str
) -> list[PublicBackgroundProcess]:
    return (
        await read_session(connection.client, session_id)
    ).state.background_processes


def _output_params(
    session_id: str, process_id: str, cursor: int = 0, from_end: bool = False
) -> BackgroundProcessOutputParams:
    return BackgroundProcessOutputParams(
        session_id=session_id,
        process_id=process_id,
        from_end=from_end,
        cursor=cursor,
        wait_ms=1_000,
        max_bytes=64_000,
    )


async def _read_output(
    started: Started, cursor: int = 0, from_end: bool = False
) -> BackgroundProcessOutputAvailableResponse:
    connection, session_id, process = started
    return BackgroundProcessOutputAvailableResponse.model_validate(
        await connection.client.request(
            "session/backgroundProcess/output",
            _output_params(session_id, process.process_id, cursor, from_end),
        )
    )


@pytest.mark.parametrize("started_by", ["agent", "subagent"])
async def test_a_client_lists_follows_and_stops_a_process(started: Started) -> None:
    """A subagent's process: the requests name the subagent's Session."""
    # Prepare
    connection, session_id, listed = started

    # Do
    output = b""
    cursor = 0
    async with asyncio.timeout(10):
        while b"ready" not in output:
            page = await _read_output(started, cursor)
            output += base64.b64decode(page.output_base64)
            cursor = page.next_cursor
    stopped = BackgroundProcessStopResponse.model_validate(
        await connection.client.request(
            "session/backgroundProcess/stop",
            BackgroundProcessStopParams(
                session_id=session_id, process_id=listed.process_id
            ),
        )
    )
    async with asyncio.timeout(10):
        while (processes := await _processes(connection, session_id))[
            0
        ].status == "running":
            await asyncio.sleep(0.05)

    # Assert
    assert (listed.command, listed.status) == (_COMMAND, "running")
    # As the runtime writes it, on both paths.
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", listed.created_at)
    assert output.startswith(b"ready")
    assert stopped.status == "stopped"
    assert [
        (process.process_id, process.status, process.created_at)
        for process in processes
    ] == [(listed.process_id, "stopped", listed.created_at)]


@pytest.mark.parametrize(
    "command", ["head -c 200000 /dev/zero | tr '\\0' a; printf END; sleep 30"]
)
async def test_a_read_from_the_end_gets_the_newest_output_and_a_read_how_far_behind_it_is(
    started: Started,
) -> None:
    """More output than a page: the newest page, and a reader at the start sees
    more is waiting.

    It also pins what the app server assumes of each runtime's output stream: a
    chunk cut at the page size, and a cursor that is a byte offset. With a
    smaller page, the read from the end stops at the oldest output and never
    sees ``END``; with another cursor, the byte cursors differ.
    """
    # Do
    async with asyncio.timeout(10):
        while not base64.b64decode(
            (latest := await _read_output(started, from_end=True)).output_base64
        ).endswith(b"END"):
            await asyncio.sleep(0.05)
    first = await _read_output(started)

    # Assert
    assert (latest.next_cursor, latest.bytes_available) == (200_003, 200_003)
    assert latest.output_start_cursor == 0
    assert len(base64.b64decode(latest.output_base64)) == 64_000
    assert latest.has_more
    assert first.next_cursor == 64_000
    assert first.bytes_available > first.next_cursor
    assert first.has_more


@pytest.mark.parametrize(
    "method", ["session/backgroundProcess/output", "session/backgroundProcess/stop"]
)
@pytest.mark.parametrize("unknown", ["process", "Session"])
async def test_an_unknown_process_is_not_found(
    started: Started, method: str, unknown: str
) -> None:
    connection, session_id, _ = started
    session_id = "no-such-session" if unknown == "Session" else session_id
    params = (
        _output_params(session_id, "no-such-process")
        if method.endswith("output")
        else BackgroundProcessStopParams(
            session_id=session_id, process_id="no-such-process"
        )
    )

    with pytest.raises(AppServerResponseError) as exc_info:
        await connection.client.request(method, params)

    assert exc_info.value.error.code is ProtocolErrorCode.NOT_FOUND


async def test_a_stop_for_a_subagent_that_is_not_loaded_is_a_conflict(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    process_services: ProcessServices,
    session_api_path: bool,
) -> None:
    """A subagent's process, after its root Session was reopened, so the subagent
    is not loaded: on the Session API path the stop fails with ``CONFLICT``
    (``harnessCode`` ``subagent_not_loaded``); the direct path answers the status
    the subagent stored.
    """

    # Prepare
    def respond(request: httpx.Request) -> httpx.Response:
        messages = json.dumps(json.loads(request.content).get("messages", []))
        if '"role": "tool"' in messages:
            return backend_contract_mistral_response("Done.")
        if "Start it for me" not in messages:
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
    options = SessionOptions(cwd=str(tmp_path), auto_approve=True)
    first = await connect_backend_contract_host(
        session_options=options,
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    session = await first.host.open_session()
    try:
        _ = [event async for event in session.act("run the build in a subagent")]
        [subagent_id] = [
            entry.detail.child_session_id
            for entry in session.history
            if isinstance(entry, PublicEffectEntry)
            and isinstance(entry.detail, SubagentEffectDetail)
        ]
        assert subagent_id is not None
        async with asyncio.timeout(10):
            while not (processes := await _processes(first, subagent_id)):
                await asyncio.sleep(0.05)
        # A Turn cut off by the close would load the subagent again.
        await until_idle(first.client, subagent_id)
    finally:
        await session.close()
        await first.host.close()
    second = await connect_backend_contract_host(
        session_options=options,
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    resumed = await second.host.resume_session(session.session_id)

    # Do
    try:
        stop = second.client.request(
            "session/backgroundProcess/stop",
            BackgroundProcessStopParams(
                session_id=subagent_id, process_id=processes[0].process_id
            ),
        )
        answer: object = await (refused(stop) if session_api_path else stop)
    finally:
        await resumed.close()
        await second.host.close()

    # Assert
    if session_api_path:
        assert isinstance(answer, ProtocolError)
        assert answer.code is ProtocolErrorCode.CONFLICT
        assert isinstance(answer.data, dict)
        assert answer.data["harnessCode"] == "subagent_not_loaded"
    else:
        stopped = BackgroundProcessStopResponse.model_validate(answer)
        assert stopped.status == "stopped"
