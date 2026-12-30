"""Telemetry, stats, notices and streamed history on the adapter's Session API path."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import json
from pathlib import Path
from typing import Any, cast

from pydantic import JsonValue
import pytest

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    CheckpointHistoryEntry,
    HistoryEntryAddedEvent,
    HistoryEntryCompletedEvent,
    HistoryEntryPatchedEvent,
    JsonPatchAppendOperation,
    MessageHistoryEntry,
    SessionTokenUsage,
    SessionUsageUpdatedEvent,
    ToolCallHistoryEntry,
    ToolResultHistoryEntry,
    TurnStartedEvent,
    TurnState,
)
from mistralai_vibe_local_harness.vibe._runtime_config import RequestSentTelemetry
from mistralai_vibe_local_harness.vibe._session_api_extensions import (
    NOTICE,
    TOOL_CLASSIFICATION,
    TOOL_GATE,
)
from mistralai_vibe_local_harness.vibe._session_api_transport import (
    LocalSessionApiTransport,
)
from tests.app_server._session_api_harness import (
    StreamBatches,
    api_adapter,
    api_host,
    publish,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
)
from vibe.app_server.events import HistoryEntryUpdated, ServerWarning, unchanged_prefix
from vibe.app_server.models import PublicSessionState
from vibe.app_server.protocol import (
    AgentStatsSnapshot,
    PageRequest,
    SessionOptions,
    SessionReadParams,
    SessionStartParams,
)


def _message(
    entry_id: str, index: int, role: str, text: str, *, generating: bool = False
) -> MessageHistoryEntry:
    return MessageHistoryEntry.model_validate({
        "id": entry_id,
        "index": index,
        "turn_id": "turn-root",
        "generation_status": "generating" if generating else "complete",
        "created_at": 1,
        "updated_at": 1,
        "role": role,
        "content": [{"type": "text", "text": text}],
    })


def _subagent_wait(state: dict[str, JsonValue], *, finished: bool) -> list[Any]:
    """The API entries of a ``subagent.wait`` effect, call then result."""
    detail: dict[str, JsonValue] = {
        "kind": "tool",
        "toolName": "subagent.wait",
        "input": {
            "agentName": "secret-agent-name",
            "timeoutMs": 10,
            "prompt": "secret prompt",
        },
        "display": {"summary": "Waiting for secret-agent-name", "statusText": "Wait"},
    }
    output = state.pop("output", None)
    common: dict[str, Any] = {
        "turn_id": "turn-root",
        "created_at": 1,
        "updated_at": 2 if finished else 1,
        "tool_call_id": "call-wait",
    }
    return [
        ToolCallHistoryEntry(
            id="effect-wait-1:call",
            index=0,
            generation_status="complete",
            tool_kind="local",
            name="subagent.wait",
            arguments=detail["input"],
            **common,
        ),
        ToolResultHistoryEntry(
            id="effect-wait-1:result",
            index=1,
            generation_status="complete" if finished else "generating",
            name="subagent.wait",
            result=output,
            annotations={
                "vibe.effect": {
                    "detail": detail,
                    "state": state,
                    "title": "subagent.wait",
                }
            },
            **common,
        ),
    ]


def _bash_call(
    call_id: str, command: str, stdout: str, *, returncode: int = 1
) -> list[Any]:
    """The API entries of a finished ``file_system.bash`` effect, call then result."""
    detail: dict[str, JsonValue] = {
        "kind": "tool",
        "toolName": "file_system.bash",
        "input": {"command": command},
        "display": {"summary": "Run a command", "statusText": "Run"},
    }
    output: dict[str, JsonValue] = {
        "type": "success",
        "content": [],
        "structured_content": {
            "command": command,
            "stdout": stdout,
            "stderr": "",
            "returncode": returncode,
            "was_truncated": False,
        },
    }
    common: dict[str, Any] = {
        "turn_id": "turn-root",
        "created_at": 1,
        "updated_at": 2,
        "tool_call_id": call_id,
        "generation_status": "complete",
        "name": "file_system.bash",
    }
    return [
        ToolCallHistoryEntry(
            id=f"effect-{call_id}:call",
            index=0,
            tool_kind="local",
            arguments=detail["input"],
            **common,
        ),
        ToolResultHistoryEntry(
            id=f"effect-{call_id}:result",
            index=1,
            result=output,
            annotations={
                "vibe.effect": {
                    "detail": detail,
                    "state": {
                        "status": "completed",
                        "outputText": stdout,
                        "durationMs": 1,
                        "display": {"success": True, "message": "Ran"},
                        "output": output,
                    },
                    "title": "file_system.bash",
                }
            },
            **common,
        ),
    ]


def _model_change() -> CheckpointHistoryEntry:
    return CheckpointHistoryEntry(
        id="checkpoint-model-change-1",
        index=0,
        generation_status="complete",
        created_at=1,
        updated_at=1,
        checkpoint_kind="model_change",
        message="Model changed to twin",
        details={"model": "twin"},
    )


def _automatic_compaction() -> CheckpointHistoryEntry:
    return CheckpointHistoryEntry(
        id="checkpoint-compaction-auto",
        index=1,
        turn_id="turn-root",
        generation_status="complete",
        created_at=1,
        updated_at=2,
        checkpoint_kind="compaction",
        message="Context compacted",
        details={"trigger": "automatic", "attempt": 1, "summaryLength": 10},
    )


def _usage(
    token: tuple[int, int], context: tuple[int, int] | None, *, cached: int = 0
) -> SessionUsageUpdatedEvent:
    return SessionUsageUpdatedEvent(
        usage=SessionTokenUsage(
            input_tokens=token[0], output_tokens=token[1], cached_input_tokens=cached
        ),
        context_tokens=sum(context) if context is not None else None,
    )


@asynccontextmanager
async def _subscribed_with_usage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    usage: SessionUsageUpdatedEvent,
    process_services: ProcessServices,
) -> AsyncIterator[UnifiedHarnessBackendAdapter]:
    """A real adapter whose initial root read reports ``usage``, as a resume does."""
    read_with_extensions = LocalSessionApiTransport.read_with_extensions

    async def read_with_usage(transport: LocalSessionApiTransport, params: Any) -> Any:
        read, extensions = await read_with_extensions(transport, params)
        if params.session_id != transport.session_id:
            return read, extensions
        state = read.state.model_copy(
            update={"usage": usage.usage, "context_tokens": usage.context_tokens}
        )
        return read.model_copy(update={"state": state}), extensions

    monkeypatch.setattr(
        LocalSessionApiTransport, "read_with_extensions", read_with_usage
    )
    host = await api_host(tmp_path, process_services=process_services)
    started = await host.start(
        SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
    )
    adapter = cast(UnifiedHarnessBackendAdapter, started.backend)
    subscription = await adapter.subscribe(
        SessionReadParams(session_id=adapter.session_id, history=PageRequest(limit=50))
    )
    try:
        yield adapter
    finally:
        await cast(Any, subscription.events).aclose()
        await host.shutdown()


def _stats(adapter: UnifiedHarnessBackendAdapter) -> AgentStatsSnapshot:
    return adapter.runtime_updated_params().runtime.stats


@pytest.mark.asyncio
async def test_streamed_text_sends_only_the_changed_entry_as_an_append(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    """*Prepare*: A real adapter whose Session holds a question and a started answer.
    *Do*: Publish a batch that appends text to the answer.
    *Assert*: Only the answer is sent to the client, as an append.
    """
    # Prepare
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        batches = StreamBatches(adapter.session_id)
        question = _message("question", 0, "user", "Stream please")
        started = _message("answer", 1, "assistant", "Hello", generating=True)
        await publish(
            adapter,
            batches.batch(
                HistoryEntryAddedEvent(entry=question),
                HistoryEntryAddedEvent(entry=started),
            ),
        )

        # Do
        events = await publish(
            adapter,
            batches.batch(
                HistoryEntryPatchedEvent(
                    entry_id="answer",
                    entry_index=1,
                    patches=[
                        JsonPatchAppendOperation(path="/content/0/text", value=" there")
                    ],
                )
            ),
        )

        # Assert
        updates = [
            event.event
            for event in events
            if isinstance(event.event, HistoryEntryUpdated)
        ]
        assert [update.entry.id for update in updates] == ["answer"]
        assert [
            (op.op, op.path, op.value)
            for op in updates[0].patch
            if op.path == "/content/0/text"
        ] == [("append", "/content/0/text", " there")]


@pytest.mark.asyncio
async def test_a_live_update_on_a_long_history_redoes_only_what_changed(
    tmp_path: Path, process_services: ProcessServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A real adapter whose Session holds 300 messages, the entries
        it links MCP apps on recorded and copied, as linking copies a tool call
        that has an MCP app.
    *Do*: Publish two live updates: a started answer, then text appended to it.
    *Assert*: After each update, every earlier entry of the client's history is
        the same object as before, and each update links only the answer: its
        cost follows what changed, not the length of the history.
    """
    # Prepare
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        batches = StreamBatches(adapter.session_id)
        roles = ("user", "assistant")
        await publish(
            adapter,
            batches.batch(
                *(
                    HistoryEntryAddedEvent(
                        entry=_message(
                            f"message-{index}", index, roles[index % 2], "Hi"
                        )
                    )
                    for index in range(300)
                )
            ),
        )
        linked: list[list[str]] = []
        apps = adapter._mcp_apps
        link = apps.apply

        def recording_link(history: Any) -> Any:
            linked.append([entry.id for entry in history])
            return [entry.model_copy() for entry in link(history)]

        monkeypatch.setattr(apps, "apply", recording_link)
        before = cast(PublicSessionState, adapter._translated_state).history or []

        # Do
        await publish(
            adapter,
            batches.batch(
                HistoryEntryAddedEvent(
                    entry=_message("answer", 300, "assistant", "Hi", generating=True)
                )
            ),
        )
        started = cast(PublicSessionState, adapter._translated_state).history or []
        await publish(
            adapter,
            batches.batch(
                HistoryEntryPatchedEvent(
                    entry_id="answer",
                    entry_index=300,
                    patches=[
                        JsonPatchAppendOperation(path="/content/0/text", value=" there")
                    ],
                )
            ),
        )
        streamed = cast(PublicSessionState, adapter._translated_state).history or []

        # Assert
        assert len(before) == 300
        assert [len(started), len(streamed)] == [301, 301]
        shared = [
            unchanged_prefix(before, started),
            unchanged_prefix(started, streamed),
        ]
        assert shared == [300, 300], "unchanged entries should stay the same objects"
        assert linked == [["answer"], ["answer"]], (
            "each live update should link MCP apps on the changed entry only"
        )


@pytest.mark.asyncio
async def test_a_terminal_subagent_wait_emits_one_content_free_event(
    tmp_path: Path,
    telemetry_events: list[dict[str, Any]],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A real adapter whose Session holds a running ``subagent.wait``.
    *Do*: Publish the wait's timed-out completion twice.
    *Assert*: One ``vibe.tool_call_finished`` with only the approved
        dimensions, and none of the agent name, prompt or error detail.
    """
    # Prepare
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        batches = StreamBatches(adapter.session_id)
        running = _subagent_wait(
            {"status": "running", "outputText": ""}, finished=False
        )
        await publish(
            adapter, batches.batch(*(HistoryEntryAddedEvent(entry=e) for e in running))
        )
        _, timed_out = _subagent_wait(
            {
                "status": "completed",
                "outputText": "",
                "durationMs": 1,
                "display": {"success": True, "message": "Wait completed"},
                "output": {
                    "type": "success",
                    "content": [],
                    "structured_content": {
                        "type": "error",
                        "error": "subagent_wait_timeout: secret timeout detail",
                    },
                },
            },
            finished=True,
        )

        # Do
        for _ in range(2):
            await publish(
                adapter, batches.batch(HistoryEntryCompletedEvent(entry=timed_out))
            )

        # Assert
        finished = [
            event
            for event in telemetry_events
            if event["event_name"] == "vibe.tool_call_finished"
        ]
        assert len(finished) == 1
        properties = finished[0]["properties"]
        assert properties["harness_backend"] == "unified"
        assert properties["tool_name"] == "subagent.wait"
        assert properties["status"] == "failure"
        assert properties["subagent_operation"] == "wait"
        assert properties["subagent_outcome"] == "timeout"
        assert properties["subagent_depth"] == 1
        serialized = repr(properties)
        assert "secret-agent-name" not in serialized
        assert "secret prompt" not in serialized
        assert "secret timeout detail" not in serialized


@pytest.mark.asyncio
async def test_shell_calls_report_quality_fields_without_their_text(
    tmp_path: Path,
    telemetry_events: list[dict[str, Any]],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A real adapter on the Session API path.
    *Do*: Publish a failing ``find`` with stderr discarded and an empty
        output, a ``pwd``, then the same ``find`` with its drive path
        re-spelled and a match, in the same turn.
    *Assert*: Each ``vibe.tool_call_finished`` carries the session's shell kind,
        the drive forms, the stderr, empty-output and non-zero-exit flags and
        the repeat kind against every earlier call of the turn, and no event
        holds the commands or the output.
    """
    # Prepare
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        batches = StreamBatches(adapter.session_id)
        calls = [
            _bash_call(
                "call-1",
                r"find C:\Users\jdoe\secret-proj -name '*.java' 2>/dev/null",
                "",
            ),
            _bash_call("call-2", "pwd", "/c/Users/jdoe/secret-proj", returncode=0),
            _bash_call(
                "call-3",
                "find /c/Users/jdoe/secret-proj -name '*.java' 2>/dev/null",
                "/c/Users/jdoe/secret-proj/Main.java",
                returncode=0,
            ),
        ]

        # Do
        for entries in calls:
            await publish(
                adapter,
                batches.batch(*(HistoryEntryAddedEvent(entry=e) for e in entries)),
            )

        # Assert
        finished = [
            event["properties"]
            for event in telemetry_events
            if event["event_name"] == "vibe.tool_call_finished"
        ]
        fields = (
            "tool_name",
            "command_environment",
            "drive_path_forms",
            "is_stderr_discarded",
            "is_output_empty",
            "is_exit_nonzero",
            "repeat_kind",
        )
        assert [tuple(event[f] for f in fields) for event in finished] == [
            ("bash", "unix", ["backslash"], True, True, True, None),
            ("bash", "unix", [], False, False, False, None),
            ("bash", "unix", ["git_bash"], True, False, False, "path_respelled"),
        ]
        sent = json.dumps(telemetry_events)
        for text in ("secret-proj", "jdoe", "Main.java", "find"):
            assert text not in sent, f"{text!r} reached telemetry"


@pytest.mark.asyncio
async def test_model_calls_count_only_the_sessions_own_agent_calls(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    """*Prepare*: A real adapter whose Session is in ``turn-root``, and the
        runtime reporting two agent calls for that Turn, one for a subagent's
        Turn and one compaction.
    *Do*: Publish the Session's next batch.
    *Assert*: The stats count the Session's own two agent calls only.
    """
    # Prepare
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        batches = StreamBatches(adapter.session_id)
        await publish(
            adapter,
            batches.batch(
                TurnStartedEvent(
                    turn=TurnState(id="turn-root", status="running", started_at=1)
                )
            ),
        )
        for purpose, turn_id in [
            ("agent", "turn-root"),
            ("agent", "child-turn"),
            ("compaction", "turn-root"),
            ("agent", "turn-root"),
        ]:
            adapter._context.request_sent.record(
                RequestSentTelemetry(
                    model="m1",
                    purpose=cast(Any, purpose),
                    iteration=0,
                    nb_context_chars=1,
                    nb_context_messages=1,
                    nb_prompt_chars=1,
                    turn_id=turn_id,
                )
            )

        # Do
        await publish(adapter, batches.batch(_usage((10, 5), None)))

        # Assert
        assert _stats(adapter).model_calls == 2


@pytest.mark.asyncio
async def test_automatic_compaction_reports_the_context_before_it(
    tmp_path: Path,
    telemetry_events: list[dict[str, Any]],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A real adapter whose Session measured a 4321-token context.
    *Do*: Publish a model change that keeps the model facts, whose usage has
        no context reading, then an automatic compaction whose batch resets
        the context reading.
    *Assert*: The gauge keeps 4321 across the model change, as the Runtime's
        own state does, and ``auto_compact_triggered`` reports it as the size
        before compaction.
    """
    # Prepare
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        batches = StreamBatches(adapter.session_id)
        await publish(adapter, batches.batch(_usage((5000, 400), (4000, 321))))

        # Do
        await publish(
            adapter,
            batches.batch(
                HistoryEntryAddedEvent(entry=_model_change()), _usage((5000, 400), None)
            ),
        )
        kept = adapter._context_tokens_before
        await publish(
            adapter,
            batches.batch(
                HistoryEntryAddedEvent(entry=_automatic_compaction()),
                _usage((5100, 410), None),
            ),
        )

        # Assert
        assert kept == 4321
        triggered = [
            event
            for event in telemetry_events
            if event["event_name"] == "vibe.auto_compact_triggered"
        ]
        assert len(triggered) == 1
        assert triggered[0]["properties"]["nb_context_tokens_before"] == 4321


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("classification", "expected", "absent"),
    [
        pytest.param(
            {
                "verdict": "prompt",
                "outcome": "escalated_denied",
                "risk_level": None,
                "user_authorization": None,
                "error_type": "ClassifierTimeout",
            },
            {
                "verdict": "prompt",
                "tool_name": "file_system.bash",
                "outcome": "escalated_denied",
                "escalated": True,
                "error_type": "ClassifierTimeout",
            },
            ["risk_level", "user_authorization", "approval_grant"],
            id="drops-null-fields",
        ),
        pytest.param(
            {"outcome": "escalated_approved", "approval_grant": "approve_for_session"},
            {"outcome": "escalated_approved", "approval_grant": "approve_for_session"},
            [],
            id="forwards-the-approval-grant",
        ),
    ],
)
async def test_a_classification_goes_to_telemetry_not_the_ui(
    tmp_path: Path,
    telemetry_events: list[dict[str, Any]],
    classification: dict[str, JsonValue],
    expected: dict[str, object],
    absent: list[str],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A real adapter and a Smart Approve classification, as the
        runtime emits it.
    *Do*: Publish a batch holding only its ``vibe.tool_classification`` item.
    *Assert*: One ``vibe.tool_classification`` telemetry event with its
        fields, null fields dropped, and no client event.
    """
    # Prepare
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        data: dict[str, JsonValue] = {
            "type": "tool_classification",
            "tool_name": "file_system.bash",
            "verdict": "prompt",
            "tier": "fast",
            "reason": "risky",
            "escalated": True,
            "latency_ms": 12.0,
            "classifier_model": "mistral-small-latest",
            "turn_id": "t1",
            "call_id": "c1",
            **classification,
        }

        # Do
        events = await publish(
            adapter,
            StreamBatches(adapter.session_id).batch(
                extensions=[(TOOL_CLASSIFICATION, data)]
            ),
        )

        # Assert
        assert events == []
        sent = [
            event
            for event in telemetry_events
            if event["event_name"] == "vibe.tool_classification"
        ]
        assert len(sent) == 1
        properties = sent[0]["properties"]
        assert {key: properties.get(key) for key in expected} == expected
        assert [key for key in absent if key in properties] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("notice", "code"),
    [
        pytest.param(
            {"level": "warning", "code": "request_too_long"},
            "request_too_long",
            id="core-code",
        ),
        pytest.param({"level": "warning"}, "warning", id="level-without-code"),
    ],
)
async def test_a_notice_shows_as_a_warning_with_its_core_code(
    tmp_path: Path,
    notice: dict[str, JsonValue],
    code: str,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A real adapter and a runtime notice, with a Core code or without.
    *Do*: Publish a batch holding its ``vibe.notice`` item.
    *Assert*: The client gets one warning with the notice's message, carrying
        the Core code, else the level.
    """
    # Prepare
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        message = "The request was too long; compacting and retrying."

        # Do
        events = await publish(
            adapter,
            StreamBatches(adapter.session_id).batch(
                extensions=[(NOTICE, {**notice, "message": message})]
            ),
        )

        # Assert
        assert [event.method for event in events] == ["warning"]
        warning = events[0].event
        assert isinstance(warning, ServerWarning)
        assert warning.params.warning.code == code
        assert warning.params.warning.message == message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        pytest.param(
            _usage((4000, 900), None, cached=3000),
            {
                "session_prompt_tokens": 4000,
                "session_completion_tokens": 900,
                "session_cached_tokens": 3000,
                "last_turn_total_tokens": 0,
                "context_tokens": 0,
            },
            id="no-context-reading",
        ),
        pytest.param(
            _usage((303_000, 75), (102_000, 25)),
            {"session_prompt_tokens": 303_000, "context_tokens": 102_025},
            id="measured-context",
        ),
    ],
)
async def test_stats_seed_from_a_resumed_sessions_usage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    usage: SessionUsageUpdatedEvent,
    expected: dict[str, int],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A Session whose read reports running token totals, with or
        without the context its last call measured, subscribed through the
        Session API.
    *Do*: Read its stats.
    *Assert*: The stats start from those totals and are priced; the context
        gauge starts at the measured context, else at zero.
    """
    # Prepare
    async with _subscribed_with_usage(
        tmp_path, monkeypatch, usage, process_services
    ) as adapter:
        # Do
        stats = _stats(adapter)

    # Assert
    assert {key: getattr(stats, key) for key in expected} == expected
    assert stats.input_price_per_million > 0


@pytest.mark.asyncio
async def test_a_gated_call_finishes_with_the_reason_the_gate_published(
    tmp_path: Path,
    telemetry_events: list[dict[str, Any]],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A real adapter, and the gate's ``vibe.tool_gate`` item for a
        shell call a session grant covered.
    *Do*: Publish the item, then the call's completion.
    *Assert*: No client event and no telemetry for the item itself; the call's
        ``vibe.tool_call_finished`` carries the reason and the grant's kind.
    """
    # Prepare
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        batches = StreamBatches(adapter.session_id)
        gate: dict[str, JsonValue] = {
            "type": "tool_gate",
            "turn_id": "turn-root",
            "action_id": "ls-1",
            "call_id": "call-ls",
            "entry_id": "effect-ls-1",
            "tool_name": "file_system.bash",
            "approval_reason": "session_grant_matched",
            "grant_scope_kind": "reads_under",
            "classifier_risk_level": None,
        }
        detail: dict[str, JsonValue] = {
            "kind": "tool",
            "toolName": "file_system.bash",
            "input": {"command": "ls ~/notes"},
            "display": {"summary": "ls", "statusText": "Run"},
        }
        common: dict[str, Any] = {
            "turn_id": "turn-root",
            "created_at": 1,
            "updated_at": 2,
            "tool_call_id": "call-ls",
        }
        entries = [
            ToolCallHistoryEntry(
                id="effect-ls-1:call",
                index=0,
                generation_status="complete",
                tool_kind="local",
                name="file_system.bash",
                arguments=detail["input"],
                **common,
            ),
            ToolResultHistoryEntry(
                id="effect-ls-1:result",
                index=1,
                generation_status="complete",
                name="file_system.bash",
                result={"type": "success", "content": []},
                annotations={
                    "vibe.effect": {
                        "detail": detail,
                        "state": {
                            "status": "completed",
                            "outputText": "",
                            "durationMs": 1,
                            "display": {"success": True, "message": "ok"},
                            "decision": "execute",
                            "approvalType": "always",
                            "approvalSource": "smart",
                        },
                        "title": "ls",
                    }
                },
                **common,
            ),
        ]

        # Do
        gate_events = await publish(
            adapter, batches.batch(extensions=[(TOOL_GATE, gate)])
        )
        await publish(
            adapter,
            batches.batch(*(HistoryEntryCompletedEvent(entry=e) for e in entries)),
        )

        # Assert
        assert gate_events == []
        assert not [
            event
            for event in telemetry_events
            if event["event_name"] == "vibe.tool_gate"
        ]
        [finished] = [
            event["properties"]
            for event in telemetry_events
            if event["event_name"] == "vibe.tool_call_finished"
        ]
        assert (finished["approval_reason"], finished["grant_scope_kind"]) == (
            "session_grant_matched",
            "reads_under",
        )


@pytest.mark.asyncio
async def test_a_signal_only_child_batch_skips_child_state_update_and_metadata_reads(
    tmp_path: Path, process_services: ProcessServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A real adapter with a tracked child Session on the Session API
        path.
    *Do*: Publish a ``vibe.tool_gate``-only batch for the child, then a
        state-changing ``TurnStartedEvent`` batch for the child.
    *Assert*: The signal-only batch records the gate without calling
        ``_child_update`` or ``read_session_metadata``; the state-changing
        batch still runs ``_child_update``.
    """
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        Session,
        SessionState,
    )
    from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
        SessionReadResponse,
    )
    from mistralai_vibe_local_harness.vibe._session_api_extensions import (
        VibeSessionReadResponse,
    )
    from vibe.app_server import _session_api_path as path_module

    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        api_path = adapter._api_path
        assert api_path is not None

        child_id = f"{adapter.session_id}-child"
        await adapter._event_id_ceilings.load(child_id)
        await api_path._adopt_child(
            child_id,
            SessionReadResponse(
                state=SessionState(
                    session=Session(
                        id=child_id,
                        root_session_id=adapter.session_id,
                        parent_session_id=adapter.session_id,
                        status="waiting",
                        created_at=1,
                        updated_at=1,
                    )
                ),
                last_event_id="0",
            ),
            VibeSessionReadResponse(
                session_id=child_id, last_event_id="0", extensions={}
            ),
        )

        child_updates = 0
        metadata_reads = 0
        original_child_update = api_path._child_update
        original_read_metadata = path_module.read_session_metadata

        async def counted_child_update(*args: Any, **kwargs: Any) -> Any:
            nonlocal child_updates
            child_updates += 1
            return await original_child_update(*args, **kwargs)

        def counted_read_metadata(*args: Any, **kwargs: Any) -> Any:
            nonlocal metadata_reads
            metadata_reads += 1
            return original_read_metadata(*args, **kwargs)

        monkeypatch.setattr(api_path, "_child_update", counted_child_update)
        monkeypatch.setattr(path_module, "read_session_metadata", counted_read_metadata)

        child_batches = StreamBatches(child_id)
        gate: dict[str, JsonValue] = {
            "type": "tool_gate",
            "turn_id": "turn-child",
            "action_id": "ls-1",
            "call_id": "call-ls",
            "entry_id": "effect-ls-1",
            "tool_name": "file_system.bash",
            "approval_reason": "classifier_prompt",
            "grant_scope_kind": None,
            "classifier_risk_level": "medium",
        }

        # Do: signal-only batch
        gate_events = await publish(
            adapter,
            child_batches.batch(extensions=[(TOOL_GATE, gate)]),
            session_id=child_id,
        )

        # Assert: signal recorded, zero child updates / metadata reads
        assert gate_events == []
        assert child_updates == 0
        assert metadata_reads == 0
        assert adapter._gate_record(child_id, "effect-ls-1") is not None

        # Do: real state-changing batch still updates the child
        await publish(
            adapter,
            child_batches.batch(
                TurnStartedEvent(
                    turn=TurnState(id="turn-child", status="running", started_at=2)
                )
            ),
            session_id=child_id,
        )
        assert child_updates == 1
        assert metadata_reads == 1


@pytest.mark.asyncio
async def test_goal_notice_published_during_child_batch_is_not_re_emitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: Any
) -> None:
    """*Prepare*: A Session API adapter with an adopted child session whose
        metadata read yields while a goal continuation notice is recorded.
    *Do*: Process a child state-changing batch, then process a root batch.
    *Assert*: The goal notice stays in ``_translated_state.history`` after the
        child batch, so the following root update does not emit a duplicate
        ``history/entryAdded`` for it.
    """
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        Session,
        SessionState,
    )
    from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
        SessionReadResponse,
    )
    from mistralai_vibe_local_harness.vibe._session_api_extensions import (
        VibeSessionReadResponse,
    )
    from vibe.app_server._goal_notices import GoalNotice
    from vibe.app_server.events import HistoryEntryAdded
    from vibe.app_server.models import GoalNoticeDetail, GoalStatus

    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        api_path = adapter._api_path
        assert api_path is not None

        child_id = f"{adapter.session_id}-child"
        await adapter._event_id_ceilings.load(child_id)
        await api_path._adopt_child(
            child_id,
            SessionReadResponse(
                state=SessionState(
                    session=Session(
                        id=child_id,
                        root_session_id=adapter.session_id,
                        parent_session_id=adapter.session_id,
                        status="waiting",
                        created_at=1,
                        updated_at=1,
                    )
                ),
                last_event_id="0",
            ),
            VibeSessionReadResponse(
                session_id=child_id, last_event_id="0", extensions={}
            ),
        )

        notice_id = "goal-continuation-race-1"
        original_read_child_metadata = api_path._read_child_metadata

        async def publish_notice_mid_child_update(child_ids: Any) -> None:
            await original_read_child_metadata(child_ids)
            await adapter.record_goal_notice(
                GoalNotice(
                    message="Working on the goal",
                    detail=GoalNoticeDetail(
                        goal_id="goal-1",
                        event="continued",
                        status=GoalStatus.ACTIVE,
                        continuation=1,
                    ),
                    entry_id=notice_id,
                ),
                turn_id="turn-root-1",
            )

        monkeypatch.setattr(
            api_path, "_read_child_metadata", publish_notice_mid_child_update
        )

        child_batches = StreamBatches(child_id)
        await publish(
            adapter,
            child_batches.batch(
                TurnStartedEvent(
                    turn=TurnState(id="turn-child", status="running", started_at=2)
                )
            ),
            session_id=child_id,
        )

        assert adapter._translated_state is not None
        assert any(
            entry.id == notice_id for entry in adapter._translated_state.history or []
        )

        root_batches = StreamBatches(adapter.session_id)
        root_events = await publish(
            adapter,
            root_batches.batch(
                TurnStartedEvent(
                    turn=TurnState(id="turn-root-1", status="running", started_at=3)
                )
            ),
            session_id=adapter.session_id,
        )
        added_notice_ids = [
            event.event.entry.id
            for event in root_events
            if isinstance(event.event, HistoryEntryAdded)
            and event.event.entry.id == notice_id
        ]
        assert added_notice_ids == []
