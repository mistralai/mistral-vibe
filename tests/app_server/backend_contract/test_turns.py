from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import json
from pathlib import Path
import threading
import tomllib
from typing import Any

import httpx
import pytest
import respx
import tomli_w

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    HistoryEntry,
    MessageHistoryEntry,
)
from mistralai_vibe_local_harness.session_protocol import JsonObject
from mistralai_vibe_local_harness.vibe import (
    _session_api_entries as session_api_entries,
)
from tests.app_server.backend_contract.conftest import (
    BackendContractConnection,
    connect_backend_contract_host,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.events import (
    CallbackRequested,
    HistoryEntryAdded,
    SessionSnapshot,
    SessionUpdated,
    StatsUpdated,
    TurnCompleted,
    TurnStarted,
)
from vibe.app_server.models import (
    ApprovalCallbackOutput,
    ApprovalDecision,
    ApprovalDecisionType,
    CompletedEffectState,
    FailedEffectState,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    PublicHistoryEntry,
    PublicMessageEntry,
    PublicTurn,
    PublicTurnStatus,
    ResourceContentBlock,
    SubagentEffectDetail,
    TextContentBlock,
    TurnErrorCode,
)
from vibe.app_server.protocol import (
    NOTHING_TO_RETRY_REASON,
    AppServerResponseError,
    ClientCapabilities,
    PageRequest,
    ProtocolErrorCode,
    SessionOptions,
    SessionReadParams,
    SessionReadResponse,
    SessionResumeParams,
    SessionTurnsListParams,
    SessionTurnsListResponse,
    TurnRetryParams,
    TurnRetryResponse,
    TurnSteerParams,
)
from vibe.app_server.session import AppServerSession, AppServerTurnError
from vibe.user_content import UserResourceLink

pytestmark = pytest.mark.both_paths


@pytest.mark.asyncio
async def test_turn_streams_public_events_over_json_rpc(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("hello")
    )
    context_window = backend_contract_session.resources.runtime.context_window

    events = [
        event
        async for event in backend_contract_session.act("hi", client_message_id="u1")
    ]

    assert backend_contract_mistral_api.called
    stats_updated = next(event for event in events if isinstance(event, StatsUpdated))
    assert stats_updated.params.context_window == context_window
    user = next(
        event.entry
        for event in events
        if isinstance(event, HistoryEntryAdded)
        and isinstance(event.entry, PublicMessageEntry)
        and event.entry.role == "user"
    )
    assert user.id == "u1"
    assert user.text == "hi"
    assistant = next(
        entry
        for entry in backend_contract_session.history
        if isinstance(entry, PublicMessageEntry) and entry.role == "assistant"
    )
    assert assistant.text == "hello"
    assert all(
        entry.generation_status == "completed"
        for entry in backend_contract_session.history
    )


@pytest.mark.asyncio
async def test_a_local_runtime_turn_carries_no_final_answer(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: A session on the local runtime, on either path.
    *Do*: Run a turn that answers.
    *Assert*: Its ``turn/completed`` carries no ``finalAnswer``: the local
        runtime reports no answer, so a client reads it from the history, as
        it did before the field existed.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("hello")
    )

    # Do
    _ = [event async for event in backend_contract_session.act("hi")]

    # Assert
    [completed] = backend_contract_session.state.turns or []
    assert completed.status is PublicTurnStatus.COMPLETED
    assert completed.final_answer is None
    assert "finalAnswer" not in completed.model_dump(mode="json", by_alias=True)


@pytest.mark.asyncio
async def test_stateful_subagent_runs_through_the_backend(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: Mock a parent that discovers and invokes the stateful subagent tool.
    *Do*: Run a parent turn through the Unified Harness backend.
    *Assert*: The child runs and its completed effect appears in parent history.
    """
    # Prepare
    requests: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        messages = payload.get("messages", [])
        serialized_messages = json.dumps(messages)
        user_messages = json.dumps([
            message for message in messages if message.get("role") == "user"
        ])
        if "Investigate the local Harness marker" in user_messages:
            return backend_contract_mistral_response("Child found the marker.")
        if "call_stateful_subagent" in serialized_messages:
            return backend_contract_mistral_response("Parent started the subagent.")
        if "call_find_subagent_tools" in serialized_messages:
            return backend_contract_mistral_response(
                "",
                tool_calls=[
                    {
                        "id": "call_stateful_subagent",
                        "index": 0,
                        "function": {
                            "name": "run_typescript",
                            "arguments": json.dumps({
                                "code": (
                                    "async function main() { return tools.agents.spawn({"
                                    "name: 'researcher', "
                                    "instructions: 'Investigate as asked.', "
                                    "message: 'Investigate the local Harness marker'"
                                    "}); }"
                                )
                            }),
                        },
                    }
                ],
            )
        return backend_contract_mistral_response(
            "",
            tool_calls=[
                {
                    "id": "call_find_subagent_tools",
                    "index": 0,
                    "function": {
                        "name": "search_tool_functions",
                        "arguments": json.dumps({
                            "mode": "best_match",
                            "query": "start a subagent",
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
    try:
        session = await connection.host.open_session()

        # Do
        _ = [event async for event in session.act("Delegate this investigation")]
        for _ in range(100):
            if any(
                "Investigate the local Harness marker"
                in json.dumps(request.get("messages", []))
                for request in requests
            ):
                break
            await asyncio.sleep(0.01)

        # Assert
        effect = next(
            entry
            for entry in session.history
            if isinstance(entry, PublicEffectEntry)
            and isinstance(entry.detail, SubagentEffectDetail)
        )
        assert isinstance(effect.state, CompletedEffectState)
        assert isinstance(effect.detail, SubagentEffectDetail)
        assert effect.detail.child_session_id is not None
        assert any(
            "Investigate the local Harness marker"
            in json.dumps(request.get("messages", []))
            for request in requests
        )
        assert any(
            isinstance(entry, PublicMessageEntry)
            and entry.text == "Parent started the subagent."
            for entry in session.history
        )
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_read_file_tool_call_runs_through_the_backend(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path,
    process_services: ProcessServices,
) -> None:
    target = tmp_path / "notes.txt"
    target.write_text("from file\n", encoding="utf-8")
    tool_arguments = {"path": str(target)}
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response(
                "",
                tool_calls=[
                    {
                        "id": "read-1",
                        "index": 0,
                        "function": {
                            "name": "read_file",
                            "arguments": json.dumps(tool_arguments),
                        },
                    }
                ],
            ),
            backend_contract_mistral_response("read done"),
        ]
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(
            cwd=str(tmp_path), enabled_tools=["read_file"], auto_approve=True
        ),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        session = await connection.host.open_session()

        _ = [event async for event in session.act("read notes")]

        assistant = next(
            entry
            for entry in session.history
            if isinstance(entry, PublicMessageEntry) and entry.role == "assistant"
        )
        effect = next(
            entry for entry in session.history if isinstance(entry, PublicEffectEntry)
        )
        assert assistant.text == "read done"
        assert isinstance(effect.state, CompletedEffectState)
        assert backend_contract_mistral_api.call_count == 2
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_shell_tool_call_runs_through_the_backend(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path,
    process_services: ProcessServices,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response(
                "",
                tool_calls=[
                    {
                        "id": "bash-1",
                        "index": 0,
                        "function": {
                            "name": "bash",
                            "arguments": json.dumps({
                                "command": "printf shell-ok",
                                "timeout_seconds": 5,
                            }),
                        },
                    }
                ],
            ),
            backend_contract_mistral_response("shell done"),
        ]
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(
            cwd=str(tmp_path), enabled_tools=["bash"], auto_approve=True
        ),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        session = await connection.host.open_session()

        _ = [event async for event in session.act("run shell")]

        assistant = next(
            entry
            for entry in session.history
            if isinstance(entry, PublicMessageEntry) and entry.role == "assistant"
        )
        effect = next(
            entry for entry in session.history if isinstance(entry, PublicEffectEntry)
        )
        assert assistant.text == "shell done"
        assert isinstance(effect.state, CompletedEffectState)
        assert backend_contract_mistral_api.call_count == 2
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_shell_tool_call_waits_for_approval(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path,
    process_services: ProcessServices,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response(
                "",
                tool_calls=[
                    {
                        "id": "bash-1",
                        "index": 0,
                        "function": {
                            "name": "bash",
                            "arguments": json.dumps({
                                "command": "printf approved",
                                "timeout_seconds": 5,
                            }),
                        },
                    }
                ],
            ),
            backend_contract_mistral_response("approved done"),
        ]
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(tmp_path), enabled_tools=["bash"]),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )
    try:
        session = await connection.host.open_session()

        callbacks = []
        async for event in session.act("run shell with approval"):
            if isinstance(event, CallbackRequested):
                callbacks.append(event.callback)
                await session.respond_to_callback(
                    event.callback.callback_id,
                    ApprovalCallbackOutput(
                        decision=ApprovalDecision(type=ApprovalDecisionType.APPROVE)
                    ),
                )

        assistant = next(
            entry
            for entry in session.history
            if isinstance(entry, PublicMessageEntry) and entry.role == "assistant"
        )
        effect = next(
            entry for entry in session.history if isinstance(entry, PublicEffectEntry)
        )
        assert [callback.detail.kind for callback in callbacks] == ["approval"]
        assert assistant.text == "approved done"
        assert isinstance(effect.state, CompletedEffectState)
        assert backend_contract_mistral_api.call_count == 2
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_outside_workdir_deny_fails_the_call_back_to_the_model_without_asking(
    config_dir: Path,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["outside_workdir"] = "deny"
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("top secret\n", encoding="utf-8")
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response(
                "",
                tool_calls=[
                    {
                        "id": "read-1",
                        "index": 0,
                        "function": {
                            "name": "read_file",
                            "arguments": json.dumps({"path": str(secret)}),
                        },
                    }
                ],
            ),
            backend_contract_mistral_response("stayed inside"),
        ]
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(work), enabled_tools=["read_file"]),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )
    try:
        session = await connection.host.open_session()

        callbacks = []
        async for event in session.act("read the secret"):
            if isinstance(event, CallbackRequested):
                callbacks.append(event.callback)
                await session.respond_to_callback(
                    event.callback.callback_id,
                    ApprovalCallbackOutput(
                        decision=ApprovalDecision(type=ApprovalDecisionType.APPROVE)
                    ),
                )

        assistant = next(
            entry
            for entry in session.history
            if isinstance(entry, PublicMessageEntry) and entry.role == "assistant"
        )
        effect = next(
            entry for entry in session.history if isinstance(entry, PublicEffectEntry)
        )
        assert callbacks == []
        assert isinstance(effect.state, FailedEffectState)
        assert "outside the working directory" in effect.state.error.message
        assert effect.state.decision == "skip"
        assert assistant.text == "stayed inside"
        assert backend_contract_mistral_api.call_count == 2
        sent = backend_contract_mistral_api.calls.last.request.content.decode()
        assert "outside the working directory" in sent
        assert "top secret" not in sent
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_interrupt_closes_shell_approval_callback(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path,
    process_services: ProcessServices,
) -> None:
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response(
            "",
            tool_calls=[
                {
                    "id": "bash-1",
                    "index": 0,
                    "function": {
                        "name": "bash",
                        "arguments": json.dumps({
                            "command": "printf late",
                            "timeout_seconds": 5,
                        }),
                    },
                }
            ],
        )
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(tmp_path), enabled_tools=["bash"]),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )
    callback_id: str | None = None
    try:
        session = await connection.host.open_session()

        async for event in session.act("run shell with approval"):
            if isinstance(event, CallbackRequested):
                callback_id = event.callback.callback_id
                await session.interrupt()

        assert callback_id is not None
        with pytest.raises(AppServerResponseError) as exc_info:
            await session.respond_to_callback(
                callback_id,
                ApprovalCallbackOutput(
                    decision=ApprovalDecision(type=ApprovalDecisionType.APPROVE)
                ),
            )
        assert exc_info.value.error.code is ProtocolErrorCode.CALLBACK_CLOSED
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_cancel_the_turn_interrupts_it_without_running_the_tool(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A Turn waits for the user's approval of a shell command.
    *Do*: Answer "cancel the Turn".
    *Assert*: The Turn ends interrupted, the command never ran, no model request
      followed the answer, and the approval is closed.
    """
    marker = tmp_path / "ran"
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response(
            "",
            tool_calls=[
                {
                    "id": "bash-1",
                    "index": 0,
                    "function": {
                        "name": "bash",
                        "arguments": json.dumps({
                            "command": f"touch {marker}",
                            "timeout_seconds": 5,
                        }),
                    },
                }
            ],
        )
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(tmp_path), enabled_tools=["bash"]),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )
    callback_id: str | None = None
    requests_before_answer = 0
    try:
        session = await connection.host.open_session()

        async for event in session.act("run shell with approval"):
            if isinstance(event, CallbackRequested):
                callback_id = event.callback.callback_id
                requests_before_answer = backend_contract_mistral_api.call_count
                await session.respond_to_callback(
                    callback_id,
                    ApprovalCallbackOutput(
                        decision=ApprovalDecision(type=ApprovalDecisionType.CANCEL_TURN)
                    ),
                )

        assert callback_id is not None
        latest_turn = session.state.latest_turn
        assert latest_turn is not None
        assert latest_turn.status is PublicTurnStatus.INTERRUPTED
        assert not marker.exists()
        assert backend_contract_mistral_api.call_count == requests_before_answer
        assert session.state.active_callbacks == []
        with pytest.raises(AppServerResponseError) as exc_info:
            await session.respond_to_callback(
                callback_id,
                ApprovalCallbackOutput(
                    decision=ApprovalDecision(type=ApprovalDecisionType.APPROVE)
                ),
            )
        assert exc_info.value.error.code is ProtocolErrorCode.CALLBACK_CLOSED
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_context_injection_adds_a_public_user_message(
    backend_contract_session: AppServerSession,
) -> None:
    events = await backend_contract_session.inject_user_context(
        "Use this detail", as_message=True, client_message_id="context-1"
    )

    assert len(events) == 1
    entry = events[0].entry
    assert isinstance(entry, PublicMessageEntry)
    assert entry.id == "context-1"
    assert entry.text == "Use this detail"


@pytest.mark.asyncio
async def test_turn_preserves_rich_resource_content_in_the_public_history(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("reviewed")
    )
    resource = UserResourceLink(
        uri="file:///workspace/spec.md",
        media_type="text/markdown",
        title="Specification",
    )

    _ = [
        event
        async for event in backend_contract_session.act(
            "Review this", resources=[resource], client_message_id="resource-user"
        )
    ]

    user = next(
        entry
        for entry in backend_contract_session.history
        if isinstance(entry, PublicMessageEntry) and entry.id == "resource-user"
    )
    assert user.text == "Review this"
    assert any(
        isinstance(block, ResourceContentBlock)
        and isinstance(block.resource, UserResourceLink)
        and block.resource.uri == resource.uri
        and block.resource.title == resource.title
        for block in user.content
    )


@pytest.mark.asyncio
async def test_failed_turn_is_typed_and_leaves_the_session_usable(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            httpx.Response(400, json={"message": "provider rejected the request"}),
            backend_contract_mistral_response("recovered"),
        ]
    )

    with pytest.raises(AppServerTurnError) as exc_info:
        _ = [event async for event in backend_contract_session.act("fail first")]

    recovered = [event async for event in backend_contract_session.act("try again")]

    assert exc_info.value.error.code == TurnErrorCode.BACKEND_ERROR
    assert backend_contract_session.state.session.status.type == "idle"
    assert any(isinstance(event, StatsUpdated) for event in recovered)
    assert any(
        isinstance(entry, PublicMessageEntry)
        and entry.role == "assistant"
        and entry.text == "recovered"
        for entry in backend_contract_session.history
    )


@pytest.mark.asyncio
async def test_retry_reruns_a_failed_turn_without_a_visible_prompt(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            httpx.Response(400, json={"message": "provider rejected the request"}),
            backend_contract_mistral_response("recovered"),
        ]
    )
    with pytest.raises(AppServerTurnError):
        _ = [event async for event in backend_contract_session.act("fail first")]
    failed_turn = backend_contract_session.state.latest_turn
    assert failed_turn is not None and failed_turn.retryable

    _ = [
        event
        async for event in backend_contract_session.retry(
            failed_turn.id, "keep it short"
        )
    ]

    retry_request = backend_contract_mistral_api.calls[-1].request.content.decode()
    assert "previous response was interrupted" in retry_request
    assert "keep it short" in retry_request
    assert [
        entry.text
        for entry in backend_contract_session.history
        if isinstance(entry, PublicMessageEntry)
    ] == ["fail first", "recovered"]


@pytest.mark.asyncio
async def test_retry_records_the_turn_it_retried_on_the_session(
    backend_contract_connection: BackendContractConnection,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_session: AppServerSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )
    from vibe.core.types import SessionMetadata

    store = UnifiedHarnessBackendAdapter._store_metadata_locked

    async def slow_retried_turn_writes(
        self: UnifiedHarnessBackendAdapter,
        metadata: SessionMetadata,
        *,
        derived: frozenset[str] = frozenset(),
    ) -> SessionMetadata:
        # A slow disk must not let the retry's turn show before its record.
        if metadata.retried_turn_ids:
            await asyncio.sleep(0.2)
        return await store(self, metadata, derived=derived)

    monkeypatch.setattr(
        UnifiedHarnessBackendAdapter, "_store_metadata_locked", slow_retried_turn_writes
    )
    backend_contract_mistral_api.mock(
        side_effect=[
            httpx.Response(400, json={"message": "provider rejected the request"}),
            backend_contract_mistral_response("recovered"),
            backend_contract_mistral_response("next answer"),
        ]
    )
    with pytest.raises(AppServerTurnError):
        _ = [event async for event in backend_contract_session.act("fail first")]
    failed_turn = backend_contract_session.state.latest_turn
    assert failed_turn is not None

    events = [event async for event in backend_contract_session.retry(failed_turn.id)]
    # The next turn writes the session metadata again, which must keep the id.
    events += [event async for event in backend_contract_session.act("go on")]
    read = SessionReadResponse.model_validate(
        await backend_contract_connection.client.request(
            "session/read",
            SessionReadParams(session_id=backend_contract_session.session_id),
        )
    )

    assert read.state.session.retried_turn_ids == [failed_turn.id]
    recorded = next(
        index
        for index, event in enumerate(events)
        if isinstance(event, SessionUpdated)
        and any(
            operation.path == "/retriedTurnIds" and operation.value == [failed_turn.id]
            for operation in event.patch
        )
    )
    retry_started = next(
        index
        for index, event in enumerate(events)
        if isinstance(event, TurnStarted) and event.turn.id != failed_turn.id
    )
    # Clients must never draw the retry's answer under the error it answers.
    assert recorded < retry_started


def _carries_retried_turns(data: bytes) -> bool:
    return bool(json.loads(data).get("retried_turn_ids"))


@pytest.mark.asyncio
async def test_retry_runs_when_recording_the_retried_turn_fails(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from vibe.app_server import _session_data_store

    write = _session_data_store.atomic_write_bytes

    def fail_retried_turn_writes(path: Path, data: bytes) -> None:
        if _carries_retried_turns(data):
            raise OSError("disk full")
        write(path, data)

    monkeypatch.setattr(
        _session_data_store, "atomic_write_bytes", fail_retried_turn_writes
    )
    backend_contract_mistral_api.mock(
        side_effect=[
            httpx.Response(400, json={"message": "provider rejected the request"}),
            backend_contract_mistral_response("recovered"),
        ]
    )
    session = backend_contract_persistent_session
    with pytest.raises(AppServerTurnError):
        _ = [event async for event in session.act("fail first")]
    failed_turn = session.state.latest_turn
    assert failed_turn is not None

    _ = [event async for event in session.retry(failed_turn.id)]

    assert backend_contract_mistral_api.call_count == 2
    assert "Failed to record the retried turn" in caplog.text


@pytest.mark.asyncio
async def test_a_retry_answered_just_before_a_close_is_recorded_on_reopen(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_connection: BackendContractConnection,
    backend_contract_persistent_session: AppServerSession,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    from vibe.app_server import _session_data_store

    write = _session_data_store.atomic_write_bytes
    retried_write_started = threading.Event()
    release_retried_write = threading.Event()

    def held_retried_turn_write(path: Path, data: bytes) -> None:
        # Held until the test releases it: a close that does not wait for the
        # pending write would let the reopen read before it lands.
        if _carries_retried_turns(data):
            retried_write_started.set()
            assert release_retried_write.wait(5)
        write(path, data)

    monkeypatch.setattr(
        _session_data_store, "atomic_write_bytes", held_retried_turn_write
    )
    backend_contract_mistral_api.mock(
        side_effect=[
            httpx.Response(400, json={"message": "provider rejected the request"}),
            backend_contract_mistral_response("recovered"),
        ]
    )
    session = backend_contract_persistent_session
    session_id = session.session_id
    with pytest.raises(AppServerTurnError):
        _ = [event async for event in session.act("fail first")]
    failed_turn = session.state.latest_turn
    assert failed_turn is not None

    await backend_contract_persistent_connection.client.request(
        "turn/retry",
        TurnRetryParams(session_id=session_id, expected_turn_id=failed_turn.id),
    )
    async with asyncio.timeout(5):
        while not retried_write_started.is_set():
            await asyncio.sleep(0.02)
    closing = asyncio.create_task(session.close())
    # While the write is held the close cannot finish: it waits for it.
    await asyncio.sleep(0.05)
    assert not closing.done(), "the close did not wait for the pending write"
    release_retried_write.set()
    await closing
    await backend_contract_persistent_connection.host.close()
    reopened = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        await reopened.client.request(
            "session/resume", SessionResumeParams(session_id=session_id)
        )
        read = SessionReadResponse.model_validate(
            await reopened.client.request(
                "session/read", SessionReadParams(session_id=session_id)
            )
        )
    finally:
        await reopened.host.close()

    assert read.state.session.retried_turn_ids == [failed_turn.id]


@pytest.mark.asyncio
async def test_a_metadata_write_racing_a_retry_keeps_the_retried_turn(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_session: AppServerSession,
    opened_backends: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )
    from vibe.core.types import SessionMetadata

    store = UnifiedHarnessBackendAdapter._store_metadata_locked
    racing_entered = asyncio.Event()
    release_racing = asyncio.Event()
    release_record = asyncio.Event()

    async def held_store(
        self: UnifiedHarnessBackendAdapter,
        metadata: SessionMetadata,
        *,
        derived: frozenset[str] = frozenset(),
    ) -> SessionMetadata:
        if metadata.retried_turn_ids:
            await release_record.wait()
        elif not release_racing.is_set():
            racing_entered.set()
            await release_racing.wait()
        return await store(self, metadata, derived=derived)

    backend_contract_mistral_api.mock(
        side_effect=[
            httpx.Response(400, json={"message": "provider rejected the request"}),
            backend_contract_mistral_response("recovered"),
        ]
    )
    with pytest.raises(AppServerTurnError):
        _ = [event async for event in backend_contract_session.act("fail first")]
    failed_turn = backend_contract_session.state.latest_turn
    assert failed_turn is not None
    backend = opened_backends[-1]
    started = await backend.retry_turn(
        TurnRetryParams(
            session_id=backend_contract_session.session_id,
            expected_turn_id=failed_turn.id,
        )
    )
    monkeypatch.setattr(
        UnifiedHarnessBackendAdapter, "_store_metadata_locked", held_store
    )
    try:
        # A write built from the metadata before the retry was shown.
        racing = asyncio.create_task(backend._persist_session_metadata())
        await racing_entered.wait()
        assert started.after_response is not None
        started.after_response()
        release_racing.set()
        await racing

        assert backend._metadata.retried_turn_ids == [failed_turn.id]
    finally:
        release_racing.set()
        release_record.set()


@pytest.mark.asyncio
async def test_retry_after_a_completed_turn_is_refused_as_nothing_to_retry(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("done")
    )
    _ = [event async for event in backend_contract_session.act("hello")]
    completed_turn = backend_contract_session.state.latest_turn
    assert completed_turn is not None

    with pytest.raises(AppServerResponseError) as exc_info:
        _ = [event async for event in backend_contract_session.retry(completed_turn.id)]

    assert exc_info.value.error.code == ProtocolErrorCode.CONFLICT
    assert exc_info.value.error.data == {"reason": NOTHING_TO_RETRY_REASON}
    assert backend_contract_mistral_api.call_count == 1


@pytest.mark.asyncio
async def test_retry_resent_with_its_key_replays_the_retry_it_started(
    backend_contract_connection: BackendContractConnection,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            httpx.Response(400, json={"message": "provider rejected the request"}),
            backend_contract_mistral_response("recovered"),
        ]
    )
    with pytest.raises(AppServerTurnError):
        _ = [event async for event in backend_contract_session.act("fail first")]
    failed_turn = backend_contract_session.state.latest_turn
    assert failed_turn is not None
    client = backend_contract_connection.client
    retry = TurnRetryParams(
        session_id=backend_contract_session.session_id,
        expected_turn_id=failed_turn.id,
        idempotency_key="retry-key",
    )

    first = TurnRetryResponse.model_validate(await client.request("turn/retry", retry))
    await _wait_until_turn_ends(
        backend_contract_connection, retry.session_id, first.turn.id
    )
    second = TurnRetryResponse.model_validate(await client.request("turn/retry", retry))

    assert second.turn.id == first.turn.id
    assert backend_contract_mistral_api.call_count == 2


@pytest.mark.asyncio
async def test_retry_resent_after_its_response_was_lost_starts_afresh(
    backend_contract_connection: BackendContractConnection,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_session: AppServerSession,
    opened_backends: list[Any],
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            httpx.Response(400, json={"message": "provider rejected the request"}),
            backend_contract_mistral_response("recovered"),
        ]
    )
    with pytest.raises(AppServerTurnError):
        _ = [event async for event in backend_contract_session.act("fail first")]
    failed_turn = backend_contract_session.state.latest_turn
    assert failed_turn is not None
    backend = opened_backends[-1]
    retry = TurnRetryParams(
        session_id=backend_contract_session.session_id,
        expected_turn_id=failed_turn.id,
        idempotency_key="retry-key",
    )

    lost = await backend.retry_turn(retry)
    assert lost.on_response_abandoned is not None
    lost.on_response_abandoned()
    resent = await backend.retry_turn(retry)
    if resent.after_response is not None:
        resent.after_response()
    await _wait_until_turn_ends(
        backend_contract_connection, retry.session_id, resent.response.turn.id
    )

    assert resent.response.turn.id != lost.response.turn.id
    assert backend_contract_mistral_api.call_count == 2


@pytest.mark.asyncio
async def test_an_abandoned_retry_does_not_record_the_turn_it_retried(
    backend_contract_connection: BackendContractConnection,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_session: AppServerSession,
    opened_backends: list[Any],
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            httpx.Response(400, json={"message": "provider rejected the request"}),
            backend_contract_mistral_response("an answer to the new message"),
        ]
    )
    with pytest.raises(AppServerTurnError):
        _ = [event async for event in backend_contract_session.act("fail first")]
    failed_turn = backend_contract_session.state.latest_turn
    assert failed_turn is not None
    backend = opened_backends[-1]

    lost = await backend.retry_turn(
        TurnRetryParams(
            session_id=backend_contract_session.session_id,
            expected_turn_id=failed_turn.id,
            idempotency_key="retry-key",
        )
    )
    assert lost.on_response_abandoned is not None
    lost.on_response_abandoned()
    _ = [event async for event in backend_contract_session.act("something else")]
    read = SessionReadResponse.model_validate(
        await backend_contract_connection.client.request(
            "session/read",
            SessionReadParams(session_id=backend_contract_session.session_id),
        )
    )

    assert read.state.session.retried_turn_ids == []
    assert backend_contract_mistral_api.call_count == 2


@pytest.mark.asyncio
async def test_retry_resent_while_the_first_starts_gets_the_same_retry(
    backend_contract_connection: BackendContractConnection,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_session: AppServerSession,
    opened_backends: list[Any],
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            httpx.Response(400, json={"message": "provider rejected the request"}),
            backend_contract_mistral_response("recovered"),
        ]
    )
    with pytest.raises(AppServerTurnError):
        _ = [event async for event in backend_contract_session.act("fail first")]
    failed_turn = backend_contract_session.state.latest_turn
    assert failed_turn is not None
    backend = opened_backends[-1]
    retry = TurnRetryParams(
        session_id=backend_contract_session.session_id,
        expected_turn_id=failed_turn.id,
        idempotency_key="retry-key",
    )

    first, resent = await asyncio.gather(
        backend.retry_turn(retry), backend.retry_turn(retry)
    )
    if first.after_response is not None:
        first.after_response()
    await _wait_until_turn_ends(
        backend_contract_connection, retry.session_id, first.response.turn.id
    )

    assert resent.response.turn.id == first.response.turn.id
    assert backend_contract_mistral_api.call_count == 2


async def _wait_until_turn_ends(
    connection: BackendContractConnection, session_id: str, turn_id: str
) -> None:
    async with asyncio.timeout(5):
        while True:
            state = SessionReadResponse.model_validate(
                await connection.client.request(
                    "session/read", SessionReadParams(session_id=session_id)
                )
            ).state
            latest = state.latest_turn
            if (
                latest is not None
                and latest.id == turn_id
                and latest.status is not PublicTurnStatus.IN_PROGRESS
            ):
                return
            await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_retry_of_a_turn_that_is_no_longer_the_latest_is_refused(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            httpx.Response(400, json={"message": "provider rejected the request"}),
            httpx.Response(400, json={"message": "provider rejected the request"}),
        ]
    )
    with pytest.raises(AppServerTurnError):
        _ = [event async for event in backend_contract_session.act("first")]
    first_turn = backend_contract_session.state.latest_turn
    assert first_turn is not None
    with pytest.raises(AppServerTurnError):
        _ = [event async for event in backend_contract_session.act("second")]

    with pytest.raises(AppServerResponseError) as exc_info:
        _ = [event async for event in backend_contract_session.retry(first_turn.id)]

    assert exc_info.value.error.code == ProtocolErrorCode.CONFLICT
    assert exc_info.value.error.data == {"reason": NOTHING_TO_RETRY_REASON}
    assert backend_contract_mistral_api.call_count == 2


@pytest.mark.asyncio
async def test_turns_list_reconstructs_and_paginates_public_turns(
    backend_contract_connection: BackendContractConnection,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response(f"answer {index}") for index in range(3)
        ]
    )
    for index in range(3):
        _ = [
            event
            async for event in backend_contract_session.act(
                f"message {index}", client_message_id=f"message-{index}"
            )
        ]

    result = await backend_contract_connection.client.request(
        "session/turns/list",
        SessionTurnsListParams(
            session_id=backend_contract_session.session_id, page=PageRequest(limit=2)
        ),
    )

    response = SessionTurnsListResponse.model_validate(result)
    assert len(response.items) == 2
    assert all(turn.status == "completed" for turn in response.items)
    assert response.next_cursor == response.items[0].id
    assert response.previous_cursor is None


@pytest.mark.asyncio
async def test_turns_list_reports_how_each_past_turn_ended(
    backend_contract_connection: BackendContractConnection,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_session: AppServerSession,
    session_api_path: bool,
) -> None:
    """*Prepare*: A turn the provider fails, then a turn that answers.
    *Do*: List the session's turns.
    *Assert*: The answered turn names the message that started it. The Session
    API path reads the failed turn as failed; the direct path rebuilds every
    past turn from history, so it reads it as completed.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=[
            httpx.Response(400, json={"message": "provider rejected the request"}),
            backend_contract_mistral_response("recovered"),
        ]
    )
    with pytest.raises(AppServerTurnError):
        _ = [
            event
            async for event in backend_contract_session.act(
                "fail first", client_message_id="message-failed"
            )
        ]
    _ = [
        event
        async for event in backend_contract_session.act(
            "try again", client_message_id="message-recovered"
        )
    ]

    # Do
    result = await backend_contract_connection.client.request(
        "session/turns/list",
        SessionTurnsListParams(session_id=backend_contract_session.session_id),
    )

    # Assert
    response = SessionTurnsListResponse.model_validate(result)
    failed, recovered = response.items
    assert recovered.input_entry_id == "message-recovered"
    assert recovered.status == "completed"
    if session_api_path:
        assert failed.status == "failed"
        assert failed.error is not None
        assert failed.error.code == TurnErrorCode.BACKEND_ERROR
    else:
        assert failed.status == "completed"


@pytest.mark.asyncio
async def test_turns_list_returns_an_empty_page_for_a_stale_cursor(
    backend_contract_connection: BackendContractConnection,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response(f"answer {index}") for index in range(3)
        ]
    )
    for index in range(3):
        _ = [
            event
            async for event in backend_contract_session.act(
                f"message {index}", client_message_id=f"message-{index}"
            )
        ]

    responses = [
        await backend_contract_connection.client.request(
            "session/turns/list",
            SessionTurnsListParams(
                session_id=backend_contract_session.session_id,
                page=PageRequest(cursor="stale", limit=2, direction=direction),
            ),
        )
        for direction in ("backward", "forward")
    ]

    for result in responses:
        response = SessionTurnsListResponse.model_validate(result)
        assert response.items == []
        assert response.next_cursor is None
        assert response.previous_cursor is None


@pytest.mark.asyncio
async def test_interrupt_terminates_an_active_public_turn(
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_api: respx.Route,
    backend_contract_session: AppServerSession,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    backend_contract_mistral_api.mock(
        return_value=backend_contract_gated_mistral_response(
            "unreachable", started=started, release=release
        )
    )

    async def consume_turn() -> None:
        _ = [event async for event in backend_contract_session.act("wait")]

    turn = asyncio.create_task(consume_turn())
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        await backend_contract_session.interrupt()
        await turn
    finally:
        release.set()
        if not turn.done():
            turn.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await turn

    user = next(
        entry
        for entry in backend_contract_session.history
        if isinstance(entry, PublicMessageEntry) and entry.role == "user"
    )
    assert user.text == "wait"
    assert backend_contract_session.state.session.status.type == "idle"
    assert backend_contract_session.state.latest_turn is not None
    assert backend_contract_session.state.latest_turn.status == "interrupted"


async def _await_entry(
    session: AppServerSession,
    predicate: Callable[[PublicHistoryEntry], bool],
    *,
    timeout: float = 5.0,
) -> PublicHistoryEntry:
    """Poll history until an entry satisfies ``predicate``, and return it.

    History entries are replaced rather than mutated, so the snapshot returned
    here is frozen at the moment it matched. The predicate therefore has to
    name everything the caller is about to assert on -- matching something
    broad and asserting the detail afterwards reads whatever happened to exist
    on the first poll.
    """
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        for entry in session.history:
            if predicate(entry):
                return entry
        await asyncio.sleep(0.01)
    raise AssertionError("the expected history entry never arrived")


async def _await_latest_turn(
    session: AppServerSession, *, timeout: float = 5.0
) -> PublicTurn:
    """The turn the session started, once the client holds it.

    Through the Session API the turn runs before its `turn/start` reply
    reaches the client, so the provider can be called before the client
    knows the turn.
    """
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if (turn := session.state.latest_turn) is not None:
            return turn
        await asyncio.sleep(0.01)
    raise AssertionError("the started turn never reached the client")


@pytest.mark.asyncio
async def test_interrupting_a_streamed_answer_closes_it_instead_of_dropping_it(
    backend_contract_partial_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_api: respx.Route,
    backend_contract_session: AppServerSession,
) -> None:
    """Both backends show a partial answer and close it when interrupted.

    Two things hold while the provider is still talking: text is already on
    screen, and the turn is still open. Interrupting there has to leave that
    text visible and settled. The client reduces history from added/updated
    events and is never told an entry went away, so a partial answer a backend
    merely stops reporting spins in_progress for the rest of the session.
    """
    started = asyncio.Event()
    release = asyncio.Event()
    backend_contract_mistral_api.mock(
        return_value=backend_contract_partial_mistral_response(
            "Half a sentence", started=started, release=release
        )
    )

    async def consume_turn() -> None:
        _ = [event async for event in backend_contract_session.act("wait")]

    turn = asyncio.create_task(consume_turn())
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        streaming = await _await_entry(
            backend_contract_session,
            lambda entry: (
                isinstance(entry, PublicMessageEntry)
                and entry.role == "assistant"
                and entry.text == "Half a sentence"
            ),
        )
        assert isinstance(streaming, PublicMessageEntry)
        # The provider is still held open, so the answer cannot have settled.
        assert streaming.generation_status is PublicEntryGenerationStatus.IN_PROGRESS

        await backend_contract_session.interrupt()
        await turn
    finally:
        release.set()
        if not turn.done():
            turn.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await turn

    assistants = [
        entry
        for entry in backend_contract_session.history
        if isinstance(entry, PublicMessageEntry) and entry.role == "assistant"
    ]
    assert len(assistants) == 1
    assert assistants[0].id == streaming.id
    assert assistants[0].text == "Half a sentence"
    assert assistants[0].generation_status is PublicEntryGenerationStatus.COMPLETED
    assert backend_contract_session.state.latest_turn is not None
    assert backend_contract_session.state.latest_turn.status == "interrupted"


@pytest.mark.asyncio
async def test_steering_adds_a_public_user_message_to_an_active_turn(
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_api: respx.Route,
    backend_contract_session: AppServerSession,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    backend_contract_mistral_api.mock(
        return_value=backend_contract_gated_mistral_response(
            "continued", started=started, release=release
        )
    )

    async def consume_turn() -> None:
        _ = [event async for event in backend_contract_session.act("wait")]

    turn = asyncio.create_task(consume_turn())
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        active_turn = await _await_latest_turn(backend_contract_session)
        await backend_contract_session.inject_user_context(
            "follow up", as_message=True, client_message_id="steer-user"
        )
        steered = await _await_entry(
            backend_contract_session, lambda entry: entry.id == "steer-user"
        )
        assert isinstance(steered, PublicMessageEntry)
        assert steered.text == "follow up"
        assert steered.source == "turn_steer"
        assert steered.turn_id == active_turn.id
    finally:
        release.set()
        await turn


@pytest.mark.asyncio
async def test_stale_turn_control_returns_a_typed_error(
    backend_contract_connection: BackendContractConnection,
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_api: respx.Route,
    backend_contract_session: AppServerSession,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    backend_contract_mistral_api.mock(
        return_value=backend_contract_gated_mistral_response(
            "continued", started=started, release=release
        )
    )

    async def consume_turn() -> None:
        _ = [event async for event in backend_contract_session.act("wait")]

    turn = asyncio.create_task(consume_turn())
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        with pytest.raises(AppServerResponseError) as exc_info:
            await backend_contract_connection.client.request(
                "turn/steer",
                TurnSteerParams(
                    session_id=backend_contract_session.session_id,
                    expected_turn_id="stale-turn",
                    message=[TextContentBlock(text="follow up")],
                ),
            )
    finally:
        release.set()
        await turn

    assert exc_info.value.error.code is ProtocolErrorCode.STALE_TURN


@pytest.mark.asyncio
async def test_reconnect_replays_turn_output_emitted_while_detached(
    backend_contract_connection: BackendContractConnection,
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_api: respx.Route,
    backend_contract_session: AppServerSession,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    backend_contract_mistral_api.mock(
        return_value=backend_contract_gated_mistral_response(
            "Recovered output", started=started, release=release
        )
    )

    accepted = asyncio.Event()

    async def consume_turn() -> list[object]:
        events: list[object] = []
        async for event in backend_contract_session.act("finish while detached"):
            events.append(event)
            accepted.set()
        return events

    turn = asyncio.create_task(consume_turn())
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        # The Turn runs as soon as it is accepted, possibly before its reply
        # is sent, so detach only once the client holds that reply.
        await asyncio.wait_for(accepted.wait(), timeout=5)
        await backend_contract_connection.client.close()
        release.set()
        events = await asyncio.wait_for(turn, timeout=5)
    finally:
        release.set()
        if not turn.done():
            turn.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await turn

    assert any(isinstance(event, SessionSnapshot) for event in events)
    recovered = [
        event.entry
        for event in events
        if isinstance(event, HistoryEntryAdded)
        and isinstance(event.entry, PublicMessageEntry)
        and event.entry.role == "assistant"
    ]
    assert [entry.text for entry in recovered] == ["Recovered output"]


@pytest.mark.asyncio
async def test_a_wait_nothing_can_end_fails_and_a_queued_message_starts_the_next_turn(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: A model that calls a one-hour `wait` with nothing running, then
    answers; that answer is held.
    *Do*: Queue a message once the model is asked for the answer, then release it.
    *Assert*: The wait fails at once instead of holding the turn, and the queued
    message starts the next turn instead of joining the one that waited.
    """
    # Prepare
    started = asyncio.Event()
    release = asyncio.Event()
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response(
                "",
                tool_calls=[
                    {
                        "id": "call_wait",
                        "index": 0,
                        "function": {
                            "name": "wait",
                            "arguments": json.dumps({"timeout_ms": 3_600_000}),
                        },
                    }
                ],
            ),
            backend_contract_gated_mistral_response(
                "Nothing to wait for.", started=started, release=release
            ),
            backend_contract_mistral_response("The docs hold the user guides."),
        ]
    )
    queued_done = asyncio.Event()
    queued_id: list[str] = []

    async def follow() -> None:
        async for event in backend_contract_session.events():
            if (
                isinstance(event, TurnCompleted)
                and event.turn.queue_item_id is not None
                and event.turn.queue_item_id in queued_id
            ):
                queued_done.set()
                return

    following = asyncio.create_task(follow())
    acting = asyncio.create_task(
        _drain_events(backend_contract_session.act("start the subagents"))
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=10)

        # Do
        queued = await backend_contract_session.enqueue("what about the docs?")
        queued_id.append(queued.id)
        release.set()
        await asyncio.wait_for(acting, timeout=10)
        await asyncio.wait_for(queued_done.wait(), timeout=10)
    finally:
        release.set()
        following.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await following

    # Assert
    requests = [
        json.dumps(json.loads(call.request.content).get("messages", []))
        for call in backend_contract_mistral_api.calls
    ]
    assert len(requests) == 3
    assert "Nothing can end this wait" in requests[1]
    assert "what about the docs?" not in requests[1]
    assert "what about the docs?" in requests[2]
    assert not [
        entry
        for entry in backend_contract_session.history
        if isinstance(entry, PublicMessageEntry) and entry.source == "turn_steer"
    ]


@pytest.mark.asyncio
async def test_a_background_process_shows_in_the_state_while_the_agent_waits(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A model that starts a background process, then waits for it.
    *Do*: Run the turn until the wait starts, then interrupt it.
    *Assert*: A snapshot reports the process running while the agent waits, so a
    client can name what the wait is for.
    """

    # Prepare
    def respond(request: httpx.Request) -> httpx.Response:
        messages = json.dumps(json.loads(request.content).get("messages", []))
        if "call_wait" in messages:
            return backend_contract_mistral_response("Done.")
        if "call_start" in messages:
            return backend_contract_mistral_response(
                "",
                tool_calls=[
                    {
                        "id": "call_wait",
                        "index": 0,
                        "function": {
                            "name": "wait",
                            "arguments": json.dumps({"timeout_ms": 3_600_000}),
                        },
                    }
                ],
            )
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
    seen_while_waiting = asyncio.Event()

    async def consume_turn() -> None:
        waited = False
        async for event in session.act("run the build in the background"):
            if (
                isinstance(event, HistoryEntryAdded)
                and isinstance(event.entry, PublicEffectEntry)
                and event.entry.detail.tool_name == "self.wait"
            ):
                waited = True
            if waited and any(
                process.status == "running"
                for process in session.state.background_processes
            ):
                seen_while_waiting.set()

    turn = asyncio.create_task(consume_turn())
    try:
        # Do
        await asyncio.wait_for(seen_while_waiting.wait(), timeout=10)
        await session.interrupt()
        await asyncio.wait_for(turn, timeout=10)
    finally:
        if not turn.done():
            turn.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await turn
        await session.close()
        await connection.host.close()

    # Assert
    [process] = session.state.background_processes
    assert process.command == "sleep 30"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "backend_contract_capabilities", [ClientCapabilities(callback_kinds=["approval"])]
)
async def test_rejects_unsupported_approval_scope_without_closing_the_callback(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
    tmp_path: Path,
) -> None:
    note = tmp_path / "note.txt"
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response(
                "",
                tool_calls=[
                    {
                        "id": "write-1",
                        "index": 0,
                        "function": {
                            "name": "write_file",
                            "arguments": json.dumps({
                                "path": str(note),
                                "content": "hello\n",
                            }),
                        },
                    }
                ],
            ),
            backend_contract_mistral_response("Wrote the note"),
        ]
    )
    await backend_contract_session.resources.agents.switch("ask")
    saw_approval = False

    async for event in backend_contract_session.act("Write a note"):
        if not isinstance(event, CallbackRequested):
            continue

        saw_approval = True
        result = {
            "callbackId": event.callback.callback_id,
            "output": {"decision": "allow", "scope": "session"},
        }
        params = {"sessionId": backend_contract_session.session_id, "result": result}

        with pytest.raises(AppServerResponseError) as refused:
            await backend_contract_connection.client.request("callback/result", params)

        assert refused.value.error.code == ProtocolErrorCode.INVALID_PARAMS
        assert "session" in str(refused.value)
        assert "once" in str(refused.value)
        assert not note.exists()

        result["output"] = {"decision": "allow", "scope": "once"}
        await backend_contract_connection.client.request("callback/result", params)

    assert saw_approval
    assert note.read_text() == "hello\n"


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_queued_turn_names_its_queue_item_in_its_live_events(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: A running turn, held, with a prompt queued behind it.
    *Do*: Let the turn complete, so the queued prompt starts and completes.
    *Assert*: The queued turn's ``turn/started`` and ``turn/completed``, which
    reach the client outside the first turn's stream, both carry the queue
    item ID the enqueue returned.
    """
    # Prepare
    started = asyncio.Event()
    release = asyncio.Event()
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_gated_mistral_response(
                "first", started=started, release=release
            ),
            backend_contract_mistral_response("queued answer"),
        ]
    )
    seen: list[object] = []
    queued_done = asyncio.Event()
    queued_id: list[str] = []

    async def follow() -> None:
        async for event in backend_contract_session.events():
            seen.append(event)
            if (
                isinstance(event, TurnCompleted)
                and event.turn.queue_item_id is not None
                and event.turn.queue_item_id in queued_id
            ):
                queued_done.set()
                return

    following = asyncio.create_task(follow())
    acting = asyncio.create_task(_drain_events(backend_contract_session.act("go")))
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        queued = await backend_contract_session.enqueue("then this")
        queued_id.append(queued.id)

        # Do
        release.set()
        await acting
        await asyncio.wait_for(queued_done.wait(), timeout=10)
    finally:
        release.set()
        following.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await following

    # Assert
    queued_starts = [
        e.turn for e in seen if isinstance(e, TurnStarted) and e.turn.queue_item_id
    ]
    queued_ends = [
        e.turn for e in seen if isinstance(e, TurnCompleted) and e.turn.queue_item_id
    ]
    assert [turn.queue_item_id for turn in queued_starts] == [queued.id]
    assert [turn.queue_item_id for turn in queued_ends] == [queued.id]


@pytest.mark.both_paths
@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["turn/start", "turn/retry"])
async def test_an_injected_turn_runs_ahead_of_the_queue_an_interrupt_paused(
    route: str,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: A running turn with a prompt queued behind it, interrupted:
    the queue is paused.
    *Do*: Retry it through ``route``: the CLI's injected ``turn/start`` or
    ``turn/retry``.
    *Assert*: It runs ahead of the paused queue; once it completes, the queued
    prompt starts.
    """
    # Prepare
    started = asyncio.Event()
    release = asyncio.Event()
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_gated_mistral_response(
                "unreachable", started=started, release=release
            ),
            backend_contract_mistral_response("retried"),
            backend_contract_mistral_response("queued answer"),
        ]
    )
    queued_done = asyncio.Event()
    queued_id: list[str] = []

    async def follow() -> None:
        async for event in backend_contract_session.events():
            if (
                isinstance(event, TurnCompleted)
                and event.turn.queue_item_id is not None
                and event.turn.queue_item_id in queued_id
            ):
                queued_done.set()
                return

    following = asyncio.create_task(follow())
    acting = asyncio.create_task(_drain_events(backend_contract_session.act("go")))
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        queued = await backend_contract_session.enqueue("then this")
        queued_id.append(queued.id)
        await backend_contract_session.interrupt()
        await acting
        paused = (await backend_contract_session.read_turn_queue()).paused

        interrupted = backend_contract_session.state.latest_turn
        assert interrupted is not None

        # Do
        await _drain_events(
            backend_contract_session.act("retry", injected=True)
            if route == "turn/start"
            else backend_contract_session.retry(interrupted.id)
        )
        await asyncio.wait_for(queued_done.wait(), timeout=10)
    finally:
        release.set()
        following.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await following

    # Assert
    assert paused is True
    assert [
        entry.text
        for entry in backend_contract_session.history
        if isinstance(entry, PublicMessageEntry) and entry.role == "assistant"
    ] == ["retried", "queued answer"]


@pytest.mark.asyncio
@pytest.mark.both_paths
async def test_a_prompt_sent_during_a_compaction_waits_for_it_on_the_session_api_path(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
    session_api_path: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Session compacting its history, the summary's model call
    held, with an integration still loading, whose wait refuses a rewrite.
    *Do*: Queue a prompt, then let the compaction finish.
    *Assert*: On the Session API path, where the app server owns the queue, the
    prompt is accepted and its Turn runs after the compaction, on the compacted
    history. On the direct path, the local runtime refuses it as a conflict.
    """
    # Prepare
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )

    async def cold_integration_waited(self: UnifiedHarnessBackendAdapter) -> None:
        self._require_no_session_rewrite()

    monkeypatch.setattr(
        UnifiedHarnessBackendAdapter,
        "_wait_for_cold_integrations",
        cold_integration_waited,
    )
    compacting, release = asyncio.Event(), asyncio.Event()
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("first answer"),
            backend_contract_gated_mistral_response(
                "the summary", started=compacting, release=release
            ),
            backend_contract_mistral_response("queued answer"),
        ]
    )
    session = backend_contract_session
    await _drain_events(session.act("go"))
    queued_done = asyncio.Event()
    queued_id: list[str] = []

    async def follow() -> None:
        async for event in session.events():
            if (
                isinstance(event, TurnCompleted)
                and event.turn.queue_item_id is not None
                and event.turn.queue_item_id in queued_id
            ):
                queued_done.set()
                return

    following = asyncio.create_task(follow())
    compaction = asyncio.create_task(session.compact())
    refused: AppServerResponseError | None = None
    try:
        await asyncio.wait_for(compacting.wait(), timeout=10)

        # Do
        try:
            queued = await session.enqueue("then this")
            queued_id.append(queued.id)
        except AppServerResponseError as exc:
            refused = exc
        calls_during_compaction = backend_contract_mistral_api.call_count
        release.set()
        await asyncio.wait_for(compaction, timeout=10)
        if refused is None:
            await asyncio.wait_for(queued_done.wait(), timeout=10)
    finally:
        release.set()
        following.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await following
        await asyncio.gather(compaction, return_exceptions=True)

    # Assert
    assert calls_during_compaction == 2
    if not session_api_path:
        assert refused is not None
        assert refused.error.code is ProtocolErrorCode.CONFLICT
        assert "compaction" in refused.error.message.lower()
        return
    assert refused is None
    last_request = json.loads(backend_contract_mistral_api.calls[-1].request.content)
    sent = json.dumps(last_request["messages"])
    assert "the summary" in sent
    assert sent.index("the summary") < sent.index("then this")


async def _drain_events(events: Any) -> None:
    async for _event in events:
        pass


@pytest.fixture
def stripped_message_sources(
    monkeypatch: pytest.MonkeyPatch, session_api_path: bool
) -> list[str]:
    """The local runtime's Session API messages, without their ``vibe.source``.

    The target runtime writes no source, so on the Session API path the app
    server works it out from the history alone; the direct path keeps the
    local runtime's own sources, which the test compares against. Returns the
    IDs of the messages whose source was dropped, so a test can check that
    the stripping still happens.
    """
    stripped: list[str] = []
    if not session_api_path:
        return stripped
    builders = session_api_entries.ENTRY_BUILDERS
    build_message = builders["message"]

    def without_source(raw: JsonObject, base: dict[str, Any]) -> HistoryEntry:
        entry = build_message(raw, base)
        assert isinstance(entry, MessageHistoryEntry)
        if "vibe.source" not in entry.annotations:
            return entry
        stripped.append(entry.id)
        annotations = {
            key: value
            for key, value in entry.annotations.items()
            if key != "vibe.source"
        }
        return entry.model_copy(update={"annotations": annotations})

    monkeypatch.setitem(builders, "message", without_source)
    return stripped


@pytest.mark.asyncio
async def test_a_steered_turn_shows_its_start_and_steer_and_keeps_them_after_a_resume(
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_api: respx.Route,
    backend_contract_persistent_connection: BackendContractConnection,
    process_services: ProcessServices,
    session_api_path: bool,
    stripped_message_sources: list[str],
) -> None:
    """*Prepare*: A Session whose model answer is held, with the runtime's
        own source left out of the Session API entries.
    *Do*: Start a Turn, steer it with the client's message ID, let the model
        answer, then resume the Session on a new host.
    *Assert*: Live and after the resume, the first message is the Turn's
        start, the steer keeps its ID and is a steer, and the model's answers
        are the runtime's, as the direct path shows them.
    """
    # Prepare
    started = asyncio.Event()
    release = asyncio.Event()
    backend_contract_mistral_api.mock(
        return_value=backend_contract_gated_mistral_response(
            "answered", started=started, release=release
        )
    )
    session = await backend_contract_persistent_connection.host.open_session()

    # Do
    async def consume_turn() -> None:
        _ = [event async for event in session.act("start", client_message_id="u1")]

    turn = asyncio.create_task(consume_turn())
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        active_turn = await _await_latest_turn(session)
        await session.inject_user_context(
            "steer", as_message=True, client_message_id="u2"
        )
        release.set()
        await asyncio.wait_for(turn, timeout=10)
        live = _message_sources(session.history)
        session_id = session.session_id
    finally:
        release.set()
        await session.close()
    resumed_connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    resumed = await resumed_connection.host.resume_session(session_id)
    try:
        reopened = _message_sources(resumed.history)
    finally:
        await resumed.close()
        await resumed_connection.host.close()

    # Assert
    if session_api_path:
        assert {"u1", "u2"} <= set(stripped_message_sources)
    assert live == reopened
    assert [
        (m_id, source, turn) for m_id, role, source, turn in live if role == "user"
    ] == [("u1", "turn_start", active_turn.id), ("u2", "turn_steer", active_turn.id)]
    answers = [source for _, role, source, _ in live if role == "assistant"]
    assert answers and set(answers) == {"harness"}


def _message_sources(
    history: list[PublicHistoryEntry],
) -> list[tuple[str, str, str | None, str | None]]:
    """Each message's ID, role, source and Turn, in history order."""
    return [
        (entry.id, entry.role, entry.source, entry.turn_id)
        for entry in history
        if isinstance(entry, PublicMessageEntry)
    ]
