from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from tests.app_server.backend_contract.conftest import (
    BackendContractConnection,
    connect_backend_contract_host,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.events import ServerWarning
from vibe.app_server.models import PublicCheckpointEntry, PublicMessageEntry
from vibe.app_server.protocol import (
    AppServerResponseError,
    ClientCapabilities,
    PageRequest,
    ProtocolErrorCode,
    SessionCompactParams,
    SessionCompactResponse,
    SessionHistoryListParams,
    SessionHistoryListResponse,
    SessionOptions,
    SessionReadParams,
    SessionReadResponse,
    SessionResumeParams,
    SessionResumeResponse,
)
from vibe.app_server.session import AppServerSession

pytestmark = pytest.mark.both_paths


@pytest.mark.asyncio
async def test_completed_turn_is_visible_in_the_persisted_session_log(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("stored")
    )

    _ = [event async for event in backend_contract_persistent_session.act("save this")]
    log = await backend_contract_persistent_session.resources.sessions.read_log()
    session_id = backend_contract_persistent_session.session_id
    await backend_contract_persistent_session.resume(session_id)

    assert log.enabled is True
    assert log.persisted is True
    assert backend_contract_persistent_session.exit_summary().session_id == (session_id)


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_empty_started_session_is_not_persisted(
    backend_contract_persistent_connection: BackendContractConnection,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: Open a session backed by persistent session logging.
    *Do*: Close it without ever starting a Turn, then inspect a new Host.
    *Assert*: The empty session has no durable log and is absent from the catalogue.
    """
    session = await backend_contract_persistent_connection.host.open_session()
    session_id = session.session_id

    log = await session.resources.sessions.read_log()
    exit_summary = session.exit_summary()
    await session.close()

    passive_connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        sessions = await passive_connection.host.list_sessions()
    finally:
        await passive_connection.host.close()

    assert log.enabled is True
    assert log.persisted is False
    assert log.path is None
    assert exit_summary.session_id is None
    assert all(item.id != session_id for item in sessions)


@pytest.mark.asyncio
@pytest.mark.unified_supported
async def test_cleared_replacement_becomes_resumable_after_its_first_turn(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    """*Prepare*: Persist one completed Turn.
    *Do*: Clear the Session, then run a Turn in its replacement.
    *Assert*: The replacement is persisted only by its first Turn.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("Before"),
            backend_contract_mistral_response("After"),
        ]
    )

    _ = [event async for event in backend_contract_persistent_session.act("first")]
    session_id = backend_contract_persistent_session.session_id
    assert backend_contract_persistent_session.exit_summary().session_id == session_id

    # Do
    await backend_contract_persistent_session.clear_history()
    replacement_session_id = backend_contract_persistent_session.session_id

    # Assert
    assert backend_contract_persistent_session.exit_summary().session_id is None

    # Do
    _ = [event async for event in backend_contract_persistent_session.act("second")]

    # Assert
    assert replacement_session_id != session_id
    assert (
        backend_contract_persistent_session.exit_summary().session_id
        == replacement_session_id
    )
    assert [
        entry.text
        for entry in backend_contract_persistent_session.history
        if isinstance(entry, PublicMessageEntry)
    ] == ["first", "Before", "second", "After"]
    assert all(
        entry.session_id == replacement_session_id
        for entry in backend_contract_persistent_session.history
    )
    assert any(
        isinstance(entry, PublicCheckpointEntry) and entry.kind == "clear"
        for entry in backend_contract_persistent_session.history
    )


@pytest.mark.asyncio
async def test_compaction_keeps_the_public_session_and_history(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("Before compaction"),
            backend_contract_mistral_response(
                "<summary>First turn completed</summary>"
            ),
        ]
    )

    _ = [
        event
        async for event in backend_contract_persistent_session.act(
            "first question", client_message_id="user-1"
        )
    ]
    session_id = backend_contract_persistent_session.session_id
    summary = await backend_contract_persistent_session.compact()

    assert summary == "First turn completed"
    assert backend_contract_persistent_session.session_id == session_id
    assert [
        entry.text
        for entry in backend_contract_persistent_session.history
        if isinstance(entry, PublicMessageEntry)
    ] == ["first question", "Before compaction"]
    assert (
        sum(
            isinstance(entry, PublicCheckpointEntry) and entry.kind == "compaction"
            for entry in backend_contract_persistent_session.history
        )
        == 1
    )


@pytest.mark.asyncio
async def test_cut_off_compaction_warns_and_keeps_the_session_usable(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("First answer"),
            backend_contract_mistral_response(
                "<summary>One turn, cut", finish_reason="length"
            ),
            backend_contract_mistral_response(
                "<summary>One turn, cut again", finish_reason="length"
            ),
            backend_contract_mistral_response("Second answer"),
            backend_contract_mistral_response("<summary>Two turns</summary>"),
        ]
    )
    session = backend_contract_persistent_session
    _ = [event async for event in session.act("First")]

    async def next_warning() -> str | None:
        async for event in session.events():
            if isinstance(event, ServerWarning):
                return event.params.warning.code
        return None

    # Do
    await session.compact()

    # Assert
    assert (
        await asyncio.wait_for(next_warning(), timeout=10)
        == "compaction_summary_cut_off"
    )
    _ = [event async for event in session.act("Second")]
    assert [
        entry.text for entry in session.history if isinstance(entry, PublicMessageEntry)
    ][-2:] == ["Second", "Second answer"]
    assert await session.compact() == "Two turns"


@pytest.mark.asyncio
async def test_unified_compaction_responds_before_checkpoint_notifications(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_connection: BackendContractConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Unified session with one completed turn and recorded client traffic.
    *Do*: Request manual compaction and wait for its checkpoint update notification.
    *Assert*: The response precedes notifications whose IDs are covered by its state.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("Before compaction"),
            backend_contract_mistral_response("<summary>Ordered summary</summary>"),
        ]
    )
    session = await backend_contract_persistent_connection.host.open_session()
    _ = [event async for event in session.act("first question")]
    client = backend_contract_persistent_connection.client
    messages: list[dict[str, Any]] = []
    changed = asyncio.Event()
    dispatch = client._dispatch

    async def record(message: dict[str, Any]) -> None:
        messages.append(message.copy())
        changed.set()
        await dispatch(message)

    monkeypatch.setattr(client, "_dispatch", record)
    request_id = f"client-{client._next_request_id}"

    # Do
    response = SessionCompactResponse.model_validate(
        await client.request(
            "session/compact", SessionCompactParams(session_id=session.session_id)
        )
    )

    async def checkpoint_update_arrived() -> None:
        while not any(
            message.get("method") == "history/entryUpdated" for message in messages
        ):
            changed.clear()
            if any(
                message.get("method") == "history/entryUpdated" for message in messages
            ):
                return
            await changed.wait()

    await asyncio.wait_for(checkpoint_update_arrived(), timeout=1)

    # Assert
    response_index = next(
        index
        for index, message in enumerate(messages)
        if message.get("id") == request_id
    )
    notifications = [
        (index, message)
        for index, message in enumerate(messages)
        if message.get("method") in {"history/entryAdded", "history/entryUpdated"}
    ]
    assert notifications
    assert all(response_index < index for index, _message in notifications)
    assert all(
        message["params"]["eventId"] <= response.state.event_id
        for _index, message in notifications
    )
    await session.close()


@pytest.mark.asyncio
async def test_compaction_reply_keeps_the_paused_turn_queue(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: A message queued behind a turn that is then interrupted, which
    pauses the queue and leaves the session idle.
    *Do*: Request manual compaction.
    *Assert*: The reply's state shows the paused queue with its message, and the
    queue still holds it afterwards: compaction does not touch the queue.
    """
    # Prepare
    started = asyncio.Event()
    release = asyncio.Event()
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_gated_mistral_response(
                "unreachable", started=started, release=release
            ),
            backend_contract_mistral_response("<summary>Interrupted turn</summary>"),
        ]
    )
    session = backend_contract_session

    async def consume_turn() -> None:
        _ = [event async for event in session.act("first question")]

    turn = asyncio.create_task(consume_turn())
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        queued = await session.enqueue("queued follow-up")
        await session.interrupt()
        await asyncio.wait_for(turn, timeout=5)
    finally:
        release.set()
        if not turn.done():
            turn.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await turn
    assert session.state.session.status.type == "idle"

    # Do
    response = SessionCompactResponse.model_validate(
        await backend_contract_connection.client.request(
            "session/compact", SessionCompactParams(session_id=session.session_id)
        )
    )

    # Assert
    assert response.summary == "Interrupted turn"
    assert response.state.turn_queue.paused is True
    assert [item.id for item in response.state.turn_queue.items] == [queued.id]
    queue_after = await session.read_turn_queue()
    assert queue_after.paused is True
    assert [item.id for item in queue_after.items] == [queued.id]


@pytest.mark.asyncio
async def test_compaction_reply_keeps_a_running_background_process(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A finished turn that left a background process running.
    *Do*: Request manual compaction.
    *Assert*: The reply's state still shows the running process: compaction
    does not stop it.
    """
    # Prepare
    compacting = False

    def respond(request: httpx.Request) -> httpx.Response:
        if compacting:
            return backend_contract_mistral_response(
                "<summary>Started the build</summary>"
            )
        messages = json.dumps(json.loads(request.content).get("messages", []))
        if "call_start" in messages:
            return backend_contract_mistral_response("Started.")
        return backend_contract_mistral_response(
            "",
            tool_calls=[
                {
                    "id": "call_start",
                    "index": 0,
                    "function": {
                        "name": "run_typescript",
                        "arguments": json.dumps({
                            "code": (
                                "async function main() { return tools.process.start("
                                "{command: 'sleep 30'}); }"
                            )
                        }),
                    },
                }
            ],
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
        [running] = session.state.background_processes
        assert running.status == "running"
        assert session.state.session.status.type == "idle"

        # Do
        compacting = True
        response = SessionCompactResponse.model_validate(
            await connection.client.request(
                "session/compact", SessionCompactParams(session_id=session.session_id)
            )
        )
    finally:
        await session.close()
        await connection.host.close()

    # Assert
    assert response.summary == "Started the build"
    assert [
        (process.process_id, process.command, process.status)
        for process in response.state.background_processes
    ] == [(running.process_id, "sleep 30", "running")]


@pytest.mark.asyncio
async def test_compaction_rejects_an_active_turn(
    backend_contract_mistral_api: respx.Route,
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: A model response that keeps one turn active.
    *Do*: Request manual compaction before the active turn completes.
    *Assert*: The backend returns the public conflict error and the turn can finish.
    """

    async def run_turn() -> None:
        _ = [event async for event in backend_contract_session.act("keep running")]

    # Prepare
    started = asyncio.Event()
    release = asyncio.Event()
    backend_contract_mistral_api.mock(
        return_value=backend_contract_gated_mistral_response(
            "finished", started=started, release=release
        )
    )
    turn = asyncio.create_task(run_turn())
    await asyncio.wait_for(started.wait(), timeout=5)

    # Do / Assert
    try:
        with pytest.raises(AppServerResponseError) as exc_info:
            await backend_contract_session.compact()
        assert exc_info.value.error.code is ProtocolErrorCode.CONFLICT
    finally:
        release.set()
        await turn


@pytest.mark.asyncio
async def test_compaction_provider_failure_is_typed(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: A completed turn followed by a provider rejection during compaction.
    *Do*: Request manual compaction.
    *Assert*: The backend returns COMPACTION_FAILED and leaves the session idle.
    """
    # Prepare

    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("Before compaction"),
            httpx.Response(400, json={"message": "provider rejected the request"}),
        ]
    )
    _ = [event async for event in backend_contract_session.act("first question")]

    # Do / Assert
    with pytest.raises(AppServerResponseError) as exc_info:
        await backend_contract_session.compact()
    assert exc_info.value.error.code is ProtocolErrorCode.COMPACTION_FAILED
    assert backend_contract_session.state.session.status.type == "idle"


@pytest.mark.asyncio
async def test_compaction_survives_a_new_host_with_the_same_public_identity(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_connection: BackendContractConnection,
    process_services: ProcessServices,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("Before compaction"),
            backend_contract_mistral_response(
                "<summary>First turn completed</summary>"
            ),
        ]
    )
    session = await backend_contract_persistent_connection.host.open_session()
    try:
        _ = [event async for event in session.act("first question")]
        session_id = session.session_id
        await session.compact()
    finally:
        await session.close()

    resumed_connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    resumed = await resumed_connection.host.resume_session(session_id)
    try:
        assert resumed.session_id == session_id
        assert [
            entry.text
            for entry in resumed.history
            if isinstance(entry, PublicMessageEntry)
        ] == ["first question", "Before compaction"]
        assert (
            sum(
                isinstance(entry, PublicCheckpointEntry) and entry.kind == "compaction"
                for entry in resumed.history
            )
            == 1
        )
    finally:
        await resumed.close()


@pytest.mark.asyncio
async def test_an_agent_change_survives_a_new_host(
    config_dir: Path,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_connection: BackendContractConnection,
    process_services: ProcessServices,
) -> None:
    """An agent switch is kept in the persisted session journal, and the agent
    and approval policy the session switched to are what it resumes on.
    """
    agents = config_dir / "agents"
    agents.mkdir()
    (agents / "reviewer.toml").write_text(
        'display_name = "Reviewer"\n', encoding="utf-8"
    )
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("Answered")
    )
    session = await backend_contract_persistent_connection.host.open_session()
    try:
        _ = [event async for event in session.act("first question")]
        session_id = session.session_id
        await session.resources.agents.switch("reviewer")
        await session.resources.agents.switch_policy("auto-approve")
    finally:
        await session.close()

    resumed_connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    resumed = await resumed_connection.host.resume_session(session_id)
    try:
        assert [
            entry.details
            for entry in resumed.history
            if isinstance(entry, PublicCheckpointEntry) and entry.kind == "agent_change"
        ] == [{"agent": "reviewer"}]
        assert resumed.resources.agents.active.name == "reviewer"
        assert resumed.resources.agents.active_policy.name == "auto-approve"
    finally:
        await resumed.close()


@pytest.mark.asyncio
async def test_in_place_rewind_preserves_identity_and_truncates_public_history(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("First answer"),
            backend_contract_mistral_response("Second answer"),
        ]
    )
    _ = [
        event
        async for event in backend_contract_persistent_session.act(
            "first", client_message_id="user-1"
        )
    ]
    _ = [
        event
        async for event in backend_contract_persistent_session.act(
            "second", client_message_id="user-2"
        )
    ]
    session_id = backend_contract_persistent_session.session_id

    rewound = await backend_contract_persistent_session.resources.sessions.rewind(
        "user-2", restore_files=False, inplace=True
    )

    assert rewound.state.session.id == session_id
    assert backend_contract_persistent_session.session_id == session_id
    assert [
        entry.text
        for entry in backend_contract_persistent_session.history
        if isinstance(entry, PublicMessageEntry)
    ] == ["first", "First answer"]
    assert any(
        isinstance(entry, PublicCheckpointEntry) and entry.kind == "rewind"
        for entry in backend_contract_persistent_session.history
    )


async def _read_state(
    connection: BackendContractConnection, session_id: str, limit: int
) -> SessionReadResponse:
    return SessionReadResponse.model_validate(
        await connection.client.request(
            "session/read",
            SessionReadParams(
                session_id=session_id, history=PageRequest(limit=limit), turns=None
            ),
        )
    )


async def _page_from_the_tail(
    connection: BackendContractConnection, session_id: str
) -> tuple[str | None, list[str]]:
    tail = await _read_state(connection, session_id, 2)
    paged = [entry.id for entry in tail.state.history or []]
    cursor = tail.state.history_before_cursor
    while cursor is not None:
        page = SessionHistoryListResponse.model_validate(
            await connection.client.request(
                "session/history/list",
                SessionHistoryListParams(
                    session_id=session_id, page=PageRequest(cursor=cursor, limit=2)
                ),
            )
        )
        paged = [*(entry.id for entry in page.items), *paged]
        cursor = page.next_cursor
    return tail.state.history_before_cursor, paged


async def _answer_three_times(
    session: AppServerSession,
    mistral_api: respx.Route,
    mistral_response: Callable[[str], httpx.Response],
) -> None:
    mistral_api.mock(
        side_effect=[mistral_response(f"answer {index}") for index in range(3)]
    )
    for index in range(3):
        _ = [event async for event in session.act(f"ask {index}")]


@pytest.mark.asyncio
async def test_a_bounded_read_pages_back_to_the_first_entry(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
) -> None:
    await _answer_three_times(
        backend_contract_session,
        backend_contract_mistral_api,
        backend_contract_mistral_response,
    )
    session_id = backend_contract_session.session_id

    full = await _read_state(backend_contract_connection, session_id, 500)
    first_cursor, paged = await _page_from_the_tail(
        backend_contract_connection, session_id
    )

    assert full.state.history_before_cursor is None
    assert first_cursor is not None
    assert paged == [entry.id for entry in full.state.history or []]


@pytest.mark.asyncio
async def test_a_read_with_null_history_gets_the_latest_entry(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
) -> None:
    await _answer_three_times(
        backend_contract_session,
        backend_contract_mistral_api,
        backend_contract_mistral_response,
    )
    session_id = backend_contract_session.session_id

    latest = await _read_state(backend_contract_connection, session_id, 1)
    read = SessionReadResponse.model_validate(
        await backend_contract_connection.client.request(
            "session/read", SessionReadParams(session_id=session_id, history=None)
        )
    )

    assert len(latest.state.history or []) == 1
    assert read.state.history == latest.state.history


@pytest.mark.asyncio
async def test_a_stored_session_preview_pages_back_to_the_first_entry(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_connection: BackendContractConnection,
    process_services: ProcessServices,
) -> None:
    session = await backend_contract_persistent_connection.host.open_session()
    try:
        await _answer_three_times(
            session, backend_contract_mistral_api, backend_contract_mistral_response
        )
        session_id = session.session_id
    finally:
        await session.close()
    viewer = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    current = await viewer.host.open_session()
    try:
        full = await _read_state(viewer, session_id, 500)
        first_cursor, paged = await _page_from_the_tail(viewer, session_id)
    finally:
        await current.close()
        await viewer.host.close()

    assert current.session_id != session_id
    assert full.state.history_before_cursor is None
    assert first_cursor is not None
    assert paged == [entry.id for entry in full.state.history or []]


@pytest.mark.asyncio
async def test_a_bounded_resume_pages_back_to_the_first_entry(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_connection: BackendContractConnection,
    process_services: ProcessServices,
) -> None:
    session = await backend_contract_persistent_connection.host.open_session()
    try:
        await _answer_three_times(
            session, backend_contract_mistral_api, backend_contract_mistral_response
        )
        session_id = session.session_id
    finally:
        await session.close()
    resumed = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        response = SessionResumeResponse.model_validate(
            await resumed.client.request(
                "session/resume",
                SessionResumeParams(session_id=session_id, history_limit=2),
            )
        )
        full = await _read_state(resumed, session_id, 500)
        paged = [entry.id for entry in response.state.history or []]
        cursor = response.state.history_before_cursor
        while cursor is not None:
            page = SessionHistoryListResponse.model_validate(
                await resumed.client.request(
                    "session/history/list",
                    SessionHistoryListParams(
                        session_id=session_id, page=PageRequest(cursor=cursor, limit=2)
                    ),
                )
            )
            paged = [*(entry.id for entry in page.items), *paged]
            cursor = page.next_cursor
    finally:
        await resumed.host.close()

    assert response.state.history_before_cursor is not None
    assert paged == [entry.id for entry in full.state.history or []]


def _write_file_call(target: Path, index: int) -> dict[str, Any]:
    return {
        "id": f"call_write_{index}",
        "index": 0,
        "function": {
            "name": "write_file",
            "arguments": json.dumps({"path": str(target), "content": f"v{index}"}),
        },
    }


@pytest.mark.asyncio
async def test_a_bounded_read_and_resume_count_a_tool_as_one_entry(
    backend_contract_persistent_config: None,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    tmp_path: Path,
) -> None:
    """A page's limit counts the client's entries, a tool's call and result as one."""
    target = tmp_path / "notes.txt"
    backend_contract_mistral_api.mock(
        side_effect=[
            response
            for index in range(3)
            for response in (
                backend_contract_mistral_response(
                    "", tool_calls=[_write_file_call(target, index)]
                ),
                backend_contract_mistral_response(f"wrote {index}"),
            )
        ]
    )
    options = SessionOptions(cwd=str(tmp_path), auto_approve=True)
    writer = await connect_backend_contract_host(
        session_options=options,
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        session = await writer.host.open_session()
        try:
            for index in range(3):
                _ = [event async for event in session.act(f"write {index}")]
            session_id = session.session_id
        finally:
            await session.close()
    finally:
        await writer.host.close()
    resumed = await connect_backend_contract_host(
        session_options=options,
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        response = SessionResumeResponse.model_validate(
            await resumed.client.request(
                "session/resume",
                SessionResumeParams(session_id=session_id, history_limit=5),
            )
        )
        full = await _read_state(resumed, session_id, 500)
        every = [entry.id for entry in full.state.history or []]
        bounded = {
            limit: await _read_state(resumed, session_id, limit)
            for limit in range(1, len(every) + 1)
        }
    finally:
        await resumed.host.close()

    assert len(every) > 5
    assert [entry.id for entry in response.state.history or []] == every[-5:]
    for limit, read in bounded.items():
        assert [entry.id for entry in read.state.history or []] == every[-limit:]
        assert (read.state.history_before_cursor is None) == (limit == len(every))
