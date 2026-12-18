"""Smart Approve on target Sessions through the app server's approval gate."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from pydantic import JsonValue
import pytest

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    ApprovalCallback,
    CallbackOpenedEvent,
)
from mistralai_vibe_local_harness.vibe._session_api_extensions import StreamBatch
from tests.app_server._runtime_hosts import LOCAL_RUNTIME
from tests.app_server.test_unified_harness_backend_adapter import _RecordingSession
from tests.stubs.fake_utility_completion import FakeUtilityCompletion
from vibe.app_server._loop_prompt import scheduled_loop_display
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._session_api_path import SessionApiPath
from vibe.app_server._session_api_streams import SessionBatch
from vibe.app_server._session_hosts import NO_SESSION_HOSTS
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
)
from vibe.app_server.models import (
    AnsweredCallbackState,
    PublicCallbackEntry,
    PublicEntryGenerationStatus,
    PublicMessageEntry,
    TextContentBlock,
    UserInputCallbackDetail,
    UserInputCallbackOutput,
)
from vibe.questions import (
    QuestionChoice,
    UserAnswer,
    UserQuestion,
    UserQuestionRequest,
    UserQuestionResult,
)

_SAFE = '{"safe": true, "risk_level": "low", "user_authorization": "high", "reason": "lists files"}'
_RISKY = '{"safe": false, "risk_level": "high", "user_authorization": "low", "reason": "deletes everything"}'


class _RecordingTelemetry:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def send_telemetry_event(self, event_name: str, properties: dict[str, Any]) -> None:
        self.events.append((event_name, dict(properties)))


class _FakeApprovalTransport:
    def __init__(self) -> None:
        self.answers: list[tuple[str, str, dict[str, JsonValue]]] = []
        self.interrupts: list[tuple[str, str, str]] = []

    async def open_approvals(self, root_session_id: str) -> list[Any]:
        return []

    async def answer(
        self, session_id: str, callback_id: str, output: Mapping[str, JsonValue]
    ) -> None:
        self.answers.append((session_id, callback_id, dict(output)))

    async def interrupt(self, session_id: str, turn_id: str, reason: str) -> None:
        self.interrupts.append((session_id, turn_id, reason))

    async def subagent_profile(self, root_session_id: str, session_id: str) -> Any:
        return None


async def _target_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    *,
    policy: str = "smart-approve",
    scheduled_loops_enabled: bool = True,
) -> tuple[
    UnifiedHarnessBackendAdapter,
    SessionApiPath,
    _FakeApprovalTransport,
    _RecordingTelemetry,
    list[tuple[str, str]],
]:
    from tests.app_server.smart_approve.test_wiring import _context, _settings

    context = await _context(tmp_path, monkeypatch, process_services, switch=True)
    assert context.agents is not None
    context.agents.switch_policy(policy)
    derivation = context.derive(_settings())
    telemetry = _RecordingTelemetry()
    session = _RecordingSession()
    session._workspace = derivation.adapter_config.workspace
    adapter = UnifiedHarnessBackendAdapter(
        cast(Any, session),
        context,
        derivation,
        runtime_host=LOCAL_RUNTIME,
        session_hosts=NO_SESSION_HOSTS,
        scheduled_loops_enabled=scheduled_loops_enabled,
    )
    adapter._telemetry = cast(Any, telemetry)
    transport = _FakeApprovalTransport()
    commands = SimpleNamespace(approvals=transport)
    path = SessionApiPath(adapter, cast(Any, commands))
    shown: list[tuple[str, str]] = []
    monkeypatch.setattr(
        path, "_show_approval", lambda sid, cid: shown.append((sid, cid))
    )
    await path._start_gate()
    return adapter, path, transport, telemetry, shown


def _bash_approval_batch(
    session_id: str, callback_id: str, command: str, *, call_id: str = "call-1"
) -> SessionBatch:
    callback = ApprovalCallback(
        id=callback_id,
        title="Run bash",
        turn_id="turn-1",
        tool_id="file_system.bash",
        tool_call_id=call_id,
        tool_kind="builtin",
        input={"command": command},
    )
    event = SimpleNamespace(
        emitted_at=1_000, payload=CallbackOpenedEvent(callback=callback)
    )
    return SessionBatch(session_id, StreamBatch(events=(cast(Any, event),)))


def _persisted(adapter: UnifiedHarnessBackendAdapter) -> None:
    """Make the test Session one that saves its folder, as a real one does."""
    cast(Any, adapter._session).ephemeral = False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scheduled_loops_enabled",),
    [pytest.param(True, id="interactive"), pytest.param(False, id="headless")],
)
async def test_target_smart_approve_allows_safe_call_and_reports_telemetry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    scheduled_loops_enabled: bool,
) -> None:
    FakeUtilityCompletion(_SAFE).install(monkeypatch)
    adapter, path, transport, telemetry, shown = await _target_path(
        tmp_path,
        monkeypatch,
        process_services,
        scheduled_loops_enabled=scheduled_loops_enabled,
    )
    _persisted(adapter)
    assert path._gate is not None
    try:
        path._gate_batch(
            _bash_approval_batch(adapter.session_id, "cb-1", "mkdir -p build/out")
        )
        await path._gate.wait_idle()
    finally:
        await path._gate.close()

    assert shown == []
    assert transport.answers == [
        (adapter.session_id, "cb-1", {"decision": "allow", "scope": "once"})
    ]
    classifications = [
        props for name, props in telemetry.events if name == "vibe.tool_classification"
    ]
    assert len(classifications) == 1
    assert classifications[0]["tool_name"] == "bash"
    assert classifications[0]["verdict"] == "allow"
    assert classifications[0]["outcome"] == "auto_approved"
    # The eval reads the record from the Session's tool-calls.jsonl.
    [record] = adapter._data_store.read_tool_calls().values()
    assert (record.session_id, record.tool_call_id) == (adapter.session_id, "call-1")
    smart_approve = cast(dict[str, Any], record.data["smart_approve"])
    assert (smart_approve["verdict"], smart_approve["outcome"]) == (
        "allow",
        "auto_approved",
    )
    queued = adapter._context.request_sent.drain()
    assert len(queued) == 1
    assert queued[0].purpose == "classify"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scheduled_loops_enabled",),
    [pytest.param(True, id="interactive"), pytest.param(False, id="headless")],
)
async def test_target_smart_approve_refuses_risky_call_and_reports_telemetry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    scheduled_loops_enabled: bool,
) -> None:
    FakeUtilityCompletion(_RISKY).install(monkeypatch)
    adapter, path, transport, telemetry, shown = await _target_path(
        tmp_path,
        monkeypatch,
        process_services,
        scheduled_loops_enabled=scheduled_loops_enabled,
    )
    _persisted(adapter)
    assert path._gate is not None
    try:
        path._gate_batch(_bash_approval_batch(adapter.session_id, "cb-2", "rm -rf /"))
        await path._gate.wait_idle()
    finally:
        await path._gate.close()

    assert shown == []
    assert len(transport.answers) == 1
    sid, cid, answer = transport.answers[0]
    assert (sid, cid) == (adapter.session_id, "cb-2")
    assert answer["decision"] == "deny"
    assert "deletes everything" in str(answer.get("reason", ""))
    classifications = [
        props for name, props in telemetry.events if name == "vibe.tool_classification"
    ]
    assert len(classifications) == 1
    assert classifications[0]["verdict"] == "prompt"
    assert classifications[0]["outcome"] == "deny_and_continue"
    [record] = adapter._data_store.read_tool_calls().values()
    smart_approve = cast(dict[str, Any], record.data["smart_approve"])
    assert (smart_approve["verdict"], smart_approve["outcome"]) == (
        "prompt",
        "deny_and_continue",
    )


@pytest.mark.asyncio
async def test_target_smart_approve_saves_a_subagents_record_under_its_own_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    FakeUtilityCompletion(_SAFE).install(monkeypatch)
    adapter, path, _transport, _telemetry, _shown = await _target_path(
        tmp_path, monkeypatch, process_services
    )
    _persisted(adapter)
    assert path._gate is not None
    try:
        path._gate_batch(_bash_approval_batch("child-1", "cb-3", "mkdir -p build"))
        await path._gate.wait_idle()
    finally:
        await path._gate.close()

    # The eval reads a subagent's lines by its own id, in its root's file.
    [key] = adapter._data_store.read_tool_calls()
    assert key == ("child-1", "call-1")


@pytest.mark.asyncio
async def test_target_smart_approve_saves_nothing_for_a_deleted_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    FakeUtilityCompletion(_SAFE).install(monkeypatch)
    adapter, path, transport, _telemetry, _shown = await _target_path(
        tmp_path, monkeypatch, process_services
    )
    _persisted(adapter)
    adapter.begin_delete()
    adapter.end_delete(deleted=True)
    assert path._gate is not None
    try:
        path._gate_batch(
            _bash_approval_batch(adapter.session_id, "cb-4", "mkdir -p build")
        )
        await path._gate.wait_idle()
    finally:
        await path._gate.close()

    assert len(transport.answers) == 1
    records = adapter._data_store.read_tool_calls().values()
    assert all("smart_approve" not in record.data for record in records)


@pytest.mark.asyncio
async def test_target_smart_approve_reads_roots_and_conversation_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    adapter, path, _transport, _telemetry, _shown = await _target_path(
        tmp_path, monkeypatch, process_services
    )
    assert path._gate is not None
    await path._gate.close()

    writable_roots, _project_roots = path._approval_roots()
    assert str(tmp_path) in writable_roots

    class _FakeState:
        @property
        def history(self) -> list[Any]:
            return [
                PublicMessageEntry(
                    id="m-1",
                    session_id=adapter.session_id,
                    turn_id="t-1",
                    created_at=1,
                    updated_at=1,
                    generation_status=PublicEntryGenerationStatus.COMPLETED,
                    role="user",
                    content=[TextContentBlock(text="Deploy the app")],
                ),
                PublicCallbackEntry(
                    id="c-1",
                    session_id=adapter.session_id,
                    turn_id="t-1",
                    created_at=2,
                    updated_at=2,
                    generation_status=PublicEntryGenerationStatus.COMPLETED,
                    callback_id="q-1",
                    title="Question",
                    detail=UserInputCallbackDetail(
                        request=UserQuestionRequest(
                            questions=[
                                UserQuestion(
                                    question="Which env?",
                                    header="Env",
                                    options=[
                                        QuestionChoice(
                                            label="staging", description="Staging"
                                        ),
                                        QuestionChoice(
                                            label="prod", description="Production"
                                        ),
                                    ],
                                )
                            ]
                        )
                    ),
                    state=AnsweredCallbackState(
                        output=UserInputCallbackOutput(
                            result=UserQuestionResult(
                                answers=[
                                    UserAnswer(question="Which env?", answer="staging")
                                ]
                            )
                        )
                    ),
                ),
                PublicMessageEntry(
                    id="m-2",
                    session_id=adapter.session_id,
                    turn_id="t-2",
                    created_at=3,
                    updated_at=3,
                    generation_status=PublicEntryGenerationStatus.COMPLETED,
                    role="user",
                    content=[TextContentBlock(text="Scheduled check")],
                    user_display_content=scheduled_loop_display("loop-1", 3),
                ),
            ]

    path._states[adapter.session_id] = cast(Any, _FakeState())
    root_facts = path._conversation_facts(adapter.session_id)
    assert root_facts.last_user_message == "Deploy the app"
    assert root_facts.answers_since_user_message == ("Which env?: staging",)
    assert root_facts.delegated is False

    missing_child_facts = path._conversation_facts("subagent-1")
    assert missing_child_facts.last_user_message is None
    assert missing_child_facts.answers_since_user_message == ()
    assert missing_child_facts.delegated is True

    adapter.record_spawned_by("starter-session", attached=True)
    delegated_root_facts = path._conversation_facts(adapter.session_id)
    assert delegated_root_facts.last_user_message == "Deploy the app"
    assert delegated_root_facts.delegated is True
