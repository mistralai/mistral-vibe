from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import AsyncIterator, Callable
import contextlib
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any, cast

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
from vibe.app_server.client import AppServerClient, AppServerConnectionClosed
from vibe.app_server.events import (
    AppServerEvent,
    ClientProjection,
    HistoryEntryAdded,
    HistoryEntryUpdated,
    ServerWarning,
    SessionSnapshot,
)
from vibe.app_server.models import (
    PublicCheckpointEntry,
    PublicEntryGenerationStatus,
    PublicMessageEntry,
    PublicSessionState,
)
from vibe.app_server.protocol import (
    AppServerResponseError,
    ClientCapabilities,
    Notification,
    PageRequest,
    ProtocolErrorCode,
    SessionCompactParams,
    SessionCompactResponse,
    SessionHistoryListParams,
    SessionHistoryListResponse,
    SessionOptions,
    SessionPinParams,
    SessionPinResponse,
    SessionReadParams,
    SessionReadResponse,
    SessionResumeParams,
    SessionResumeResponse,
)
from vibe.app_server.server import AppServer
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


@pytest.mark.asyncio
@pytest.mark.unified_supported
async def test_a_resume_whose_plugin_snapshot_is_missing_answers_a_conflict(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A persisted Session whose pinned plugin snapshot the store lost.
    *Do*: Resume it from a new connection, through the real resume path.
    *Assert*: The answer is a conflict that names `plugin_restore_failed` and why.
    """
    from mistralai_vibe_local_harness.vibe._host import UnifiedHarnessSessionBackendHost
    from mistralai_vibe_local_harness.vibe.plugins import (
        PluginRestoreDiagnostic,
        PluginRestoreDiagnosticCode,
        PluginRestoreError,
    )

    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("stored")
    )
    session = backend_contract_persistent_session
    _ = [event async for event in session.act("save this")]
    session_id = session.session_id
    await session.close()

    async def snapshot_is_gone(*_: Any, **__: Any) -> None:
        raise PluginRestoreError([
            PluginRestoreDiagnostic(
                code=PluginRestoreDiagnosticCode.SNAPSHOT_UNAVAILABLE,
                plugin_name="lint",
                message="the snapshot is gone",
            )
        ])

    monkeypatch.setattr(
        UnifiedHarnessSessionBackendHost, "_restore_plugins", snapshot_is_gone
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        with pytest.raises(AppServerResponseError) as refused:
            await connection.client.request(
                "session/resume", SessionResumeParams(session_id=session_id)
            )
    finally:
        await connection.host.close()

    error = refused.value.error
    assert error.code is ProtocolErrorCode.CONFLICT
    data = cast(dict[str, Any], error.data)
    assert data["harnessCode"] == "plugin_restore_failed"
    assert data["details"]["diagnostics"][0]["code"] == "plugin_snapshot_unavailable"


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


type _WireMessages = dict[AppServerClient, list[dict[str, Any]]]


@pytest.fixture
def wire_messages(monkeypatch: pytest.MonkeyPatch) -> _WireMessages:
    """Record from the first frame on each connection, including replacement clients."""
    messages: _WireMessages = defaultdict(list)
    dispatch = AppServerClient._dispatch

    async def record(client: AppServerClient, message: dict[str, Any]) -> None:
        messages[client].append(message)
        await dispatch(client, message)

    monkeypatch.setattr(AppServerClient, "_dispatch", record)
    return messages


def _compaction_entries(state: PublicSessionState) -> list[PublicCheckpointEntry]:
    return [
        entry
        for entry in state.history or []
        if isinstance(entry, PublicCheckpointEntry) and entry.kind == "compaction"
    ]


async def _next_compaction_entry(
    events: AsyncIterator[AppServerEvent], status: PublicEntryGenerationStatus
) -> PublicCheckpointEntry:
    async with asyncio.timeout(5):
        async for event in events:
            if (
                isinstance(event, HistoryEntryAdded | HistoryEntryUpdated)
                and isinstance(event.entry, PublicCheckpointEntry)
                and event.entry.kind == "compaction"
                and event.entry.generation_status == status
            ):
                return event.entry
    raise AssertionError(f"No {status} compaction checkpoint")


@dataclass(frozen=True)
class _RunningCompaction:
    fails: bool
    release: asyncio.Event
    reply: asyncio.Task[dict[str, Any]]
    request_id: str
    messages: list[dict[str, Any]]


@pytest_asyncio.fixture(params=[False, True], ids=["success", "failure"])
async def running_compaction(
    request: pytest.FixtureRequest,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    backend_contract_persistent_connection: BackendContractConnection,
    wire_messages: _WireMessages,
) -> AsyncIterator[_RunningCompaction]:
    session = backend_contract_persistent_session
    client = backend_contract_persistent_connection.client
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("Before compaction")
    )
    _ = [event async for event in session.act("first question")]
    started, release = asyncio.Event(), asyncio.Event()
    fails = request.param

    async def summarize(_request: httpx.Request) -> httpx.Response:
        started.set()
        await release.wait()
        if fails:
            return httpx.Response(400, json={"message": "provider rejected summary"})
        return backend_contract_mistral_response("<summary>Ordered summary</summary>")

    backend_contract_mistral_api.mock(side_effect=summarize)
    messages = wire_messages[client]
    messages.clear()
    request_id = f"client-{client._next_request_id}"
    reply = asyncio.create_task(
        client.request(
            "session/compact", SessionCompactParams(session_id=session.session_id)
        )
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        yield _RunningCompaction(fails, release, reply, request_id, messages)
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(reply, return_exceptions=True), timeout=5)


def _assert_outcome(entry: PublicCheckpointEntry, fails: bool) -> None:
    assert entry.generation_status == "completed"
    assert isinstance(entry.details, dict)
    if fails:
        assert entry.details.get("error")
    else:
        assert entry.details.get("error") is None
        assert entry.details["summaryLength"] == len("Ordered summary")


@pytest.mark.asyncio
async def test_manual_compaction_announces_start_then_replies_before_terminal_update(
    running_compaction: _RunningCompaction,
    backend_contract_persistent_session: AppServerSession,
    backend_contract_persistent_connection: BackendContractConnection,
) -> None:
    session = backend_contract_persistent_session
    client = backend_contract_persistent_connection.client
    compact = running_compaction
    async with contextlib.aclosing(session.events()) as events:
        running = await _next_compaction_entry(
            events, PublicEntryGenerationStatus.IN_PROGRESS
        )
        assert not compact.reply.done()
        before = (await read_session(client, session.session_id)).state
        assert _compaction_entries(before) == [running]
        assert before.session.context_usage is not None
        assert before.session.context_usage.total_tokens > 0

        compact.release.set()
        response = None
        if compact.fails:
            with pytest.raises(AppServerResponseError) as exc_info:
                await compact.reply
            assert exc_info.value.error.code is ProtocolErrorCode.COMPACTION_FAILED
        else:
            response = SessionCompactResponse.model_validate(await compact.reply)
            assert response.summary == "Ordered summary"
        terminal = await _next_compaction_entry(
            events, PublicEntryGenerationStatus.COMPLETED
        )

    assert terminal.id == running.id
    _assert_outcome(terminal, compact.fails)
    final = (await read_session(client, session.session_id)).state
    assert _compaction_entries(final) == [terminal]
    assert final.session.status.type == "idle"
    if response is not None:
        assert _compaction_entries(response.state) == [terminal]
        assert response.state.session.context_usage == final.session.context_usage
        assert final.session.context_usage is not None
        assert final.session.context_usage.total_tokens == 0
    else:
        assert final.session.context_usage == before.session.context_usage

    # The engine can retry the summary. It still adds only one checkpoint and
    # sends only one terminal patch. All but the running add follow the reply.
    phases: list[str] = []
    for msg in compact.messages:
        if msg.get("id") == compact.request_id:
            phases.append("reply")
            continue
        method = msg.get("method")
        if method not in {"history/entryAdded", "history/entryUpdated"}:
            continue
        params = msg["params"]
        if response is not None:
            assert params["eventId"] <= response.state.event_id
        if (
            method == "history/entryAdded"
            and params["entry"].get("kind") == "compaction"
        ):
            assert PublicCheckpointEntry.model_validate(params["entry"]) == running
            phases.append("start")
        else:
            assert "reply" in phases, msg
            if (
                method == "history/entryUpdated"
                and params["entryId"] == running.id
                and any(
                    patch["path"] == "/generationStatus"
                    and patch.get("value") == "completed"
                    for patch in params["patch"]
                )
            ):
                phases.append("terminal")
    assert phases == ["start", "reply", "terminal"]


@pytest.mark.asyncio
@pytest.mark.parametrize("running_compaction", [False], indirect=True, ids=["success"])
async def test_session_start_cannot_replace_a_compacting_session(
    running_compaction: _RunningCompaction,
    backend_contract_persistent_session: AppServerSession,
    backend_contract_persistent_connection: BackendContractConnection,
) -> None:
    client = backend_contract_persistent_connection.client
    session = backend_contract_persistent_session
    compact = running_compaction
    try:
        with pytest.raises(AppServerResponseError) as refused:
            await asyncio.wait_for(client.request("session/start"), timeout=5)
        assert refused.value.error.code is ProtocolErrorCode.CONFLICT
        compact.release.set()
        response = SessionCompactResponse.model_validate(
            await asyncio.wait_for(compact.reply, timeout=5)
        )
        assert response.state.session.id == session.session_id
        assert response.summary == "Ordered summary"
    finally:
        # A broken switch can leave the original RPC unanswered on a live client.
        compact.reply.cancel()


async def _disconnect_during_resume(
    client: AppServerClient, session_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.app_server._dispatch import DispatchResult
    from vibe.app_server.server import AppServer

    entered = asyncio.Event()
    dispatch = AppServer._dispatch_request

    async def hold_resume(
        server: AppServer, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult:
        if method == "session/resume":
            # Attachment has begun, but this connection has not received the reply.
            entered.set()
            await asyncio.Future[None]()
        return await dispatch(server, method, raw_params)

    with monkeypatch.context() as patch:
        patch.setattr(AppServer, "_dispatch_request", hold_resume)
        resume = asyncio.create_task(
            client.request("session/resume", SessionResumeParams(session_id=session_id))
        )
        try:
            await entered.wait()
            await client.close()
            with pytest.raises(AppServerConnectionClosed):
                await resume
        finally:
            resume.cancel()
            await asyncio.gather(resume, return_exceptions=True)


def _reduce_compaction_wire(
    projection: ClientProjection, messages: list[dict[str, Any]], checkpoint_id: str
) -> list[PublicCheckpointEntry]:
    """Apply the numbered root stream, without the SDK's automatic read on a gap."""
    updates: list[PublicCheckpointEntry] = []
    for message in messages:
        params = message.get("params", {})
        if "eventId" not in params:
            continue
        assert params["eventId"] == projection.last_event_id + 1, message["method"]
        event = projection.consume(Notification.model_validate(message))
        if isinstance(event, HistoryEntryUpdated) and event.entry.id == checkpoint_id:
            assert isinstance(event.entry, PublicCheckpointEntry)
            updates.append(event.entry)
    return updates


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "interrupt_resume", [False, True], ids=["attached", "mid-resume"]
)
async def test_reconnecting_during_manual_compaction_resumes_the_running_checkpoint(
    running_compaction: _RunningCompaction,
    backend_contract_persistent_session: AppServerSession,
    backend_contract_persistent_connection: BackendContractConnection,
    interrupt_resume: bool,
    wire_messages: _WireMessages,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = backend_contract_persistent_session
    old_client = backend_contract_persistent_connection.client
    compact = running_compaction
    async with contextlib.aclosing(session.events()) as events:
        running = await _next_compaction_entry(
            events, PublicEntryGenerationStatus.IN_PROGRESS
        )
        async with asyncio.timeout(5):
            if interrupt_resume:
                await _disconnect_during_resume(
                    old_client, session.session_id, monkeypatch
                )
            else:
                await old_client.close()
            with pytest.raises(AppServerConnectionClosed):
                await compact.reply
            async for event in events:
                if isinstance(event, SessionSnapshot):
                    resumed = event.state
                    break
            else:
                pytest.fail("No snapshot after reconnect")
            assert resumed.session.id == session.session_id
            assert _compaction_entries(resumed) == [running]
            client = session._connection.current
            assert client is not None and client is not old_client
            # The reconnecting client has only initialized and resumed so far.
            # Seed the replica from that wire reply, not mutable SDK state.
            messages = wire_messages[client]
            resume_reply = next(
                msg["result"] for msg in messages if "state" in msg.get("result", {})
            )
            projection = ClientProjection(
                SessionResumeResponse.model_validate(resume_reply).state
            )
            assert _compaction_entries(projection.state) == [running]
            read = await read_session(client, session.session_id)
            assert _compaction_entries(read.state) == [running]
        compact.release.set()
        terminal = await _next_compaction_entry(
            events, PublicEntryGenerationStatus.COMPLETED
        )

    assert terminal.id == running.id
    _assert_outcome(terminal, compact.fails)
    final = await read_session(client, session.session_id)
    assert _compaction_entries(final.state) == [terminal]
    assert _reduce_compaction_wire(projection, messages, running.id) == [terminal]
    assert projection.last_event_id == final.state.event_id
    assert projection.history == final.state.history
    assert projection.state.session.context_usage == final.state.session.context_usage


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
    backend_contract_connection: BackendContractConnection,
    wire_messages: _WireMessages,
) -> None:
    """*Prepare*: A model response that keeps one turn active.
    *Do*: Request manual compaction before the active turn completes.
    *Assert*: The conflict produces no compaction checkpoint and the turn can finish.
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

    messages = wire_messages[backend_contract_connection.client]
    messages.clear()

    # Do / Assert
    try:
        with pytest.raises(AppServerResponseError) as exc_info:
            await backend_contract_session.compact()
        assert exc_info.value.error.code is ProtocolErrorCode.CONFLICT
    finally:
        release.set()
        await turn

    final = await read_session(
        backend_contract_connection.client, backend_contract_session.session_id
    )
    assert not _compaction_entries(final.state)
    assert not any(
        msg.get("method") == "history/entryAdded"
        and msg["params"]["entry"].get("kind") == "compaction"
        for msg in messages
    )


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


@contextlib.asynccontextmanager
async def _prepared_reply(
    compact: _RunningCompaction, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[None]:
    """Pause only this compact's successful send; other requests remain routable."""
    prepared, send_reply = asyncio.Event(), asyncio.Event()
    send = AppServer._send

    async def delay_reply(server: AppServer, message: dict[str, Any]) -> None:
        if message.get("id") == compact.request_id and "result" in message:
            prepared.set()
            await send_reply.wait()
        await send(server, message)

    monkeypatch.setattr(AppServer, "_send", delay_reply)

    compact.release.set()
    try:
        await asyncio.wait_for(prepared.wait(), timeout=5)
        yield
    finally:
        send_reply.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("running_compaction", [False], indirect=True, ids=["success"])
async def test_history_pages_share_the_checkpoint_visible_before_the_compact_reply(
    running_compaction: _RunningCompaction,
    backend_contract_persistent_session: AppServerSession,
    backend_contract_persistent_connection: BackendContractConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even a finished summary remains in progress on both read routes until sent."""
    compact = running_compaction
    session = backend_contract_persistent_session
    client = backend_contract_persistent_connection.client

    async def page(request: PageRequest) -> SessionHistoryListResponse:
        return SessionHistoryListResponse.model_validate(
            await client.request(
                "session/history/list",
                SessionHistoryListParams(session_id=session.session_id, page=request),
            )
        )

    async with _prepared_reply(compact, monkeypatch):
        read = await read_session(client, session.session_id)
        history = read.state.history or []
        (running,) = _compaction_entries(read.state)
        assert running.generation_status == "in_progress"
        newest = await page(PageRequest(limit=1))
        assert newest.items == [running]
        assert newest.next_cursor == running.id
        older = await page(PageRequest(limit=1, cursor=newest.next_cursor))
        assert older.items == history[-2:-1]
        assert (
            await page(
                PageRequest(limit=1, cursor=older.items[0].id, direction="forward")
            )
        ).items == [running]
    terminal = SessionCompactResponse.model_validate(await compact.reply)
    (completed,) = _compaction_entries(terminal.state)
    assert completed.id == running.id and completed.generation_status == "completed"
    assert (await page(PageRequest(limit=1))).items == [completed]


@pytest.mark.asyncio
@pytest.mark.parametrize("running_compaction", [False], indirect=True, ids=["success"])
async def test_acknowledged_pin_is_visible_during_compaction(
    running_compaction: _RunningCompaction,
    backend_contract_persistent_session: AppServerSession,
    backend_contract_persistent_connection: BackendContractConnection,
) -> None:
    """A progress snapshot must cover a pin the client already saw and had acknowledged."""
    session = backend_contract_persistent_session
    client = backend_contract_persistent_connection.client
    async with contextlib.aclosing(session.events()) as events:
        running = await _next_compaction_entry(
            events, PublicEntryGenerationStatus.IN_PROGRESS
        )
    pin = SessionPinResponse.model_validate(
        await client.request(
            "session/pin", SessionPinParams(session_id=session.session_id, pinned=True)
        )
    )
    assert pin.pinned_at is not None
    (cursor,) = [
        m["params"]["eventId"]
        for m in running_compaction.messages
        if m.get("method") == "session/updated"
        and any(
            op["path"] == "/pinnedAt" and op["value"] == pin.pinned_at
            for op in m["params"]["patch"]
        )
    ]
    read = await read_session(client, session.session_id)
    assert not running_compaction.reply.done()
    assert read.state.session.pinned_at == pin.pinned_at
    assert read.last_event_id == read.state.event_id >= cursor
    assert _compaction_entries(read.state) == [running]


def _pin_update(messages: list[dict[str, Any]], pinned_at: int | None) -> int:
    """The event ID of the one update that set ``pinnedAt`` to ``pinned_at``."""
    (event_id,) = [
        m["params"]["eventId"]
        for m in messages
        if m.get("method") == "session/updated"
        and any(
            op["path"] == "/pinnedAt" and op["value"] == pinned_at
            for op in m["params"]["patch"]
        )
    ]
    return event_id


@pytest.mark.asyncio
@pytest.mark.parametrize("running_compaction", [False], indirect=True, ids=["success"])
async def test_a_pin_crossing_the_prepared_reply_reads_back_its_acknowledged_value(
    running_compaction: _RunningCompaction,
    backend_contract_persistent_session: AppServerSession,
    backend_contract_persistent_connection: BackendContractConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = backend_contract_persistent_connection.client
    sid = backend_contract_persistent_session.session_id

    async def pin(*, pinned: bool) -> SessionPinResponse:
        return SessionPinResponse.model_validate(
            await client.request(
                "session/pin", SessionPinParams(session_id=sid, pinned=pinned)
            )
        )

    async def pin_and_read() -> tuple[SessionPinResponse, SessionReadResponse]:
        pinned = await pin(pinned=True)
        return pinned, await read_session(client, sid)

    async with _prepared_reply(running_compaction, monkeypatch):
        task = asyncio.create_task(pin_and_read())
        # Either the pin or its following read may wait for the terminal prefix.
        # Do not cancel the outstanding request or replace it with a fresh read.
        await asyncio.wait({task}, timeout=0.25)
    pinned, read = await asyncio.wait_for(task, timeout=5)
    assert pinned.pinned_at is not None
    assert read.state.session.pinned_at == pinned.pinned_at
    # The read's cursor covers the update that announced the pin.
    messages = running_compaction.messages
    assert read.last_event_id >= _pin_update(messages, pinned.pinned_at)
    # The live state kept the pin, so unpinning is announced too.
    await running_compaction.reply
    assert (await pin(pinned=False)).pinned_at is None
    assert _pin_update(messages, None) > read.last_event_id
