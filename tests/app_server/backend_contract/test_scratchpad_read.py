"""`session/scratchpad/read` shows the notes the agent saved, without a model call."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import json

import httpx
import pytest
import respx

from tests.app_server.backend_contract.conftest import (
    BackendContractConnection,
    refused,
    until_idle,
)
from vibe.app_server._model import validate_wire
from vibe.app_server._unified_scratchpad import SCRATCHPAD_TOOL_NAME
from vibe.app_server.protocol import (
    ProtocolErrorCode,
    ScratchpadFile,
    SessionScratchpadReadParams,
    SessionScratchpadReadResponse,
)
from vibe.app_server.session import AppServerSession

pytestmark = pytest.mark.both_paths


async def _read(
    connection: BackendContractConnection, session_id: str
) -> SessionScratchpadReadResponse:
    return validate_wire(
        SessionScratchpadReadResponse,
        await connection.client.request(
            "session/scratchpad/read",
            SessionScratchpadReadParams(session_id=session_id),
        ),
    )


def _save_note(
    build_response: Callable[..., httpx.Response], path: str, content: str
) -> httpx.Response:
    arguments = {"action": "write", "path": path, "content": content}
    return build_response(
        "",
        tool_calls=[
            {
                "id": "call-1",
                "index": 0,
                "function": {
                    "name": SCRATCHPAD_TOOL_NAME,
                    "arguments": json.dumps(arguments),
                },
            }
        ],
    )


@pytest.mark.asyncio
async def test_a_session_that_saved_no_note_reads_an_empty_scratchpad(
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: A new session whose agent never used its scratchpad.
    *Do*: Read the scratchpad.
    *Assert*: It holds no note.
    """
    view = await _read(backend_contract_connection, backend_contract_session.session_id)

    assert view.files == []
    assert view.omitted_files == 0


@pytest.mark.asyncio
async def test_a_note_the_agent_saved_reads_back_without_a_model_call(
    backend_contract_connection: BackendContractConnection,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: A turn whose model saves a note with the scratchpad tool.
    *Do*: Read the scratchpad once the turn ends.
    *Assert*: The note reads back as written, and the read made no model call.
    """
    backend_contract_mistral_api.mock(
        side_effect=[
            _save_note(backend_contract_mistral_response, "plan.md", "Ship it"),
            backend_contract_mistral_response("Saved"),
        ]
    )
    _ = [event async for event in backend_contract_session.act("plan it")]
    model_calls = backend_contract_mistral_api.call_count

    view = await _read(backend_contract_connection, backend_contract_session.session_id)

    assert view.files == [ScratchpadFile(path="plan.md", content="Ship it")]
    assert backend_contract_mistral_api.call_count == model_calls


@pytest.mark.asyncio
async def test_the_scratchpad_reads_while_a_turn_runs(
    backend_contract_connection: BackendContractConnection,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: A note saved in a first turn, and a second turn held open.
    *Do*: Read the scratchpad while the second turn runs.
    *Assert*: The read answers with the note before the turn ends.
    """
    started = asyncio.Event()
    release = asyncio.Event()
    backend_contract_mistral_api.mock(
        side_effect=[
            _save_note(backend_contract_mistral_response, "plan.md", "Ship it"),
            backend_contract_mistral_response("Saved"),
            backend_contract_gated_mistral_response(
                "Done", started=started, release=release
            ),
        ]
    )
    session_id = backend_contract_session.session_id
    _ = [event async for event in backend_contract_session.act("plan it")]
    await backend_contract_session.enqueue("keep going")
    await asyncio.wait_for(started.wait(), timeout=5)

    try:
        view = await asyncio.wait_for(
            _read(backend_contract_connection, session_id), timeout=5
        )
    finally:
        release.set()
        await until_idle(backend_contract_connection.client, session_id)

    assert view.files == [ScratchpadFile(path="plan.md", content="Ship it")]


@pytest.mark.asyncio
async def test_another_sessions_scratchpad_is_not_found(
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: A session attached to the connection.
    *Do*: Read the scratchpad of a session id the connection does not serve.
    *Assert*: The read is refused as not found.
    """
    error = await refused(_read(backend_contract_connection, "not-this-session"))

    assert error.code == ProtocolErrorCode.NOT_FOUND
