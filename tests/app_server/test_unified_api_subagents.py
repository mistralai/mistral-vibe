"""Subagent updates, retries and Smart Approve telemetry as the root's client sees them."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
import json
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

from mistralai_vibe_local_harness.protocol import (
    RustCompletionResultToolCallPart,
    RustCompletionSucceededEvent,
    RustTextContentBlock,
    RustTokenUsage,
)
from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    BackgroundProcess,
    BackgroundProcessesUpdatedEvent,
    CheckpointHistoryEntry,
    HistoryEntryAddedEvent,
    HistoryEntryCompletedEvent,
    MessageHistoryEntry,
    RetryState,
    SessionRetryUpdatedEvent,
    SessionUpdatedEvent,
)
from mistralai_vibe_local_harness.session_protocol import (
    BackgroundProcessOutputAvailable,
    PublicBackgroundProcess,
)
from mistralai_vibe_local_harness.vibe import _local_actions
from mistralai_vibe_local_harness.vibe._session_api_extensions import (
    TOOL_CLASSIFICATION,
)
from tests.app_server._session_api_harness import (
    ApiAdapter,
    StreamBatches,
    api_adapter,
    forwarding,
    model_answer,
    publish,
)
from tests.app_server.test_unified_api_telemetry import _bash_call, _usage
from tests.conftest import build_test_vibe_config
from tests.core.telemetry.test_telemetry_send import _original_send_telemetry_event
from tests.stubs.app_server import FakeSessionBackendServices
from tests.stubs.subagent_programs import spawn_only, spawn_two
from vibe.app_server._history_pages import before_cursor
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._session_api_session import context_size
from vibe.app_server._session_backend_port import (
    SessionBackendError,
    SessionBackendEvent,
)
from vibe.app_server._target_observations import CompactionRecord
from vibe.app_server.events import (
    ChildSessionUpdated,
    SessionSnapshot,
    TurnCompleted,
    TurnRetrying,
)
from vibe.app_server.models import (
    IdleSessionStatus,
    PublicRetryCategory,
    TextContentBlock,
)
from vibe.app_server.protocol import (
    ArtifactCreatedParams,
    PageRequest,
    ProtocolErrorCode,
    SessionHistoryListParams,
    SessionOptions,
    SessionReadParams,
    TurnStartParams,
)
from vibe.core.git.forge_sync import ForgeSyncError


class _RootSpawnsHeldChild:
    """The root spawns subagent "researcher", which answers only once released."""

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.root_completions = 0

    async def __call__(
        self, action: Any, _messages: Any, _tools: Any, _config: Any, **_kwargs: Any
    ) -> RustCompletionSucceededEvent:
        if action.turn_id is not None and action.turn_id.startswith("child-"):
            await self.release.wait()
            return model_answer(action, [RustTextContentBlock(text="child done")])
        self.root_completions += 1
        if self.root_completions > 1:
            return model_answer(action, [RustTextContentBlock(text="done")])
        spawn = RustCompletionResultToolCallPart(
            id="program-1",
            name="run_typescript",
            arguments_json=json.dumps({"code": spawn_only("researcher", "Look")}),
        )
        return model_answer(action, [spawn], finish_reason="tool_call")


@pytest_asyncio.fixture
async def root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> AsyncIterator[ApiAdapter]:
    """A root on the Session API path whose model spawns one held subagent."""
    model = _RootSpawnsHeldChild()
    monkeypatch.setattr(_local_actions, "execute_completion", model)
    options = SessionOptions(cwd=str(tmp_path), auto_approve=True)
    try:
        async with api_adapter(
            tmp_path, options=options, process_services=process_services
        ) as harness:
            yield harness
    finally:
        model.release.set()


@dataclass
class _Spawned:
    child_id: str
    updates: list[SessionBackendEvent]


async def _spawn_child(root: ApiAdapter) -> _Spawned:
    """Start the root Turn that spawns the subagent, and read the root's events
    until a ``ChildSessionUpdated`` shows the subagent running.
    """
    await root.adapter.start_turn(
        TurnStartParams(
            session_id=root.adapter.session_id,
            message=[TextContentBlock(text="Delegate")],
        )
    )
    updates: list[SessionBackendEvent] = []
    async with asyncio.timeout(10):
        async for backend_event in root.events:
            event = backend_event.event
            if not isinstance(event, ChildSessionUpdated):
                continue
            updates.append(backend_event)
            if event.child_session.status.type == "running":
                return _Spawned(event.child_session.id, updates)
    raise AssertionError("The root's event stream ended before the subagent ran")


async def _until_turn_completed(root: ApiAdapter) -> None:
    async with asyncio.timeout(10):
        async for backend_event in root.events:
            if isinstance(backend_event.event, TurnCompleted):
                return
    raise AssertionError("The root's event stream ended before its Turn completed")


@pytest.mark.asyncio
async def test_a_subscription_replaces_a_seeded_subagent_with_its_live_state(
    root: ApiAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A root whose subagent runs after the root's Turn ended, seeded
        again from its persisted child record with a stale idle state.
    *Do*: Subscribe to the root, which opens the subagent's stream.
    *Assert*: The subagent's state is its live, running state, not the seeded one.
    """
    # Prepare
    adapter = root.adapter
    child_id = (await _spawn_child(root)).child_id
    await _until_turn_completed(root)
    await cast(Any, root.events).aclose()
    del adapter._child_states[child_id]
    host = cast(Any, adapter._host)
    list_children = host.list

    async def stale_child_listing(**kwargs: Any) -> Any:
        listed = await list_children(**kwargs)
        return replace(
            listed,
            items=tuple(
                replace(
                    item,
                    session=item.session.model_copy(
                        update={"status": IdleSessionStatus(), "updated_at": 1}
                    ),
                )
                for item in listed.items
            ),
        )

    with monkeypatch.context() as patched:
        patched.setattr(host, "list", stale_child_listing)
        await adapter.seed_persisted_child_states()
    assert adapter._child_listings[child_id].updated_at == 1

    # Do
    subscription = await adapter.subscribe(
        SessionReadParams(session_id=adapter.session_id, history=PageRequest(limit=100))
    )
    await cast(Any, subscription.events).aclose()

    # Assert
    live = adapter._child_states[child_id].session
    assert live.status.type == "running"
    assert live.updated_at > 1
    [listed] = subscription.snapshot.state.child_sessions
    assert listed.status.type == "running"


@pytest.mark.asyncio
async def test_a_history_cursor_of_ours_is_stale_for_a_subagent_session(
    root: ApiAdapter,
) -> None:
    """*Prepare*: A root with a subagent, and a position cursor of ours.
    *Do*: List the subagent's history from that cursor.
    *Assert*: It is refused as stale, not read as an entry ID that no history
        holds, which would widen the read to the whole history.
    """
    # Prepare
    adapter = root.adapter
    child_id = (await _spawn_child(root)).child_id
    cursor = before_cursor(child_id, 0, 3)

    # Do
    with pytest.raises(SessionBackendError) as refused:
        await adapter._history_list(
            SessionHistoryListParams(
                session_id=child_id, page=PageRequest(cursor=cursor, limit=10)
            )
        )

    # Assert
    assert refused.value.code is ProtocolErrorCode.STALE_CURSOR


@pytest.mark.asyncio
async def test_a_switch_turned_off_mid_session_leaves_its_subagents_on_the_api(
    root: ApiAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A root opened with the Session API switch on, then the
        switch turned off and the configuration pushed into the root again,
        as a rollback of the switch does.
    *Do*: Start the root Turn that spawns a subagent.
    *Assert*: The subagent runs and the root follows it, because the root
        keeps the path it opened with and its subagents inherit it.
    """
    # Prepare
    adapter = root.adapter
    monkeypatch.setenv("VIBE_EXPERIMENTAL_LOCAL_RUNTIME_SESSION_API", "false")
    await adapter._context.config_orchestrator.reload()
    assert not adapter._context.config_orchestrator.config.experimental_local_runtime_session_api
    await adapter._apply_derivation()

    # Do
    child_id = (await _spawn_child(root)).child_id

    # Assert
    running = adapter._session.adapter_config
    assert running is not None
    assert running.session_api
    assert adapter._child_states[child_id].session.status.type == "running"


@pytest.mark.asyncio
async def test_a_subagent_retry_notifies_under_its_own_id_and_updates_only_its_replica(
    root: ApiAdapter,
) -> None:
    """*Prepare*: A root whose subagent runs and is followed on its own stream.
    *Do*: Publish a subagent batch that starts a provider retry, then one that
        clears it.
    *Assert*: The start sends one ``turn/retrying`` under the subagent's ID;
        the start and the clear each send one snapshot on the subagent's own
        sequence and nothing for the root, and the clear leaves no retry.
    """
    # Prepare
    adapter = root.adapter
    child_id = (await _spawn_child(root)).child_id
    batches = StreamBatches(child_id)
    api_path = adapter._api_path
    assert api_path is not None
    child_turn_id = api_path._states[child_id]._active_turn_id()
    assert child_turn_id is not None
    retry = RetryState(
        turn_id=child_turn_id,
        call_id="child-call-1",
        category="rate_limited",
        detail="HTTP 429",
        retry_at=1,
        retry_attempt=1,
    )

    # Do
    started = await publish(
        adapter,
        batches.batch(SessionRetryUpdatedEvent(retrying=retry)),
        session_id=child_id,
    )
    cleared = await publish(
        adapter,
        batches.batch(SessionRetryUpdatedEvent(retrying=None)),
        session_id=child_id,
    )

    # Assert
    notices = [event for event in started if event.method == "turn/retrying"]
    assert len(notices) == 1
    assert isinstance(notices[0].event, TurnRetrying)
    assert notices[0].session_id == child_id
    assert notices[0].event.params.category is PublicRetryCategory.RATE_LIMITED
    assert notices[0].event_id is None
    # The subagent's snapshots come only on its own sequence, for the clients
    # that keep a replica of it.
    for events in (started, cleared):
        snapshots = [
            event for event in events if isinstance(event.event, SessionSnapshot)
        ]
        assert len(snapshots) == 1
        assert snapshots[0].child_session
        assert snapshots[0].session_id == child_id
    assert all(event.child_session for event in cleared)
    assert adapter._child_states[child_id].retrying is None


@pytest.mark.asyncio
async def test_a_subagent_message_comes_on_its_own_sequence(root: ApiAdapter) -> None:
    """*Prepare*: A root whose subagent runs and is followed on its own stream.
    *Do*: Publish a subagent batch that adds an assistant message.
    *Assert*: The message comes as a ``history/entryAdded`` for the subagent,
        numbered right after the subagent's last event, and a live read of the
        subagent answers the state that event leaves.
    """
    # Prepare
    adapter = root.adapter
    child_id = (await _spawn_child(root)).child_id
    before = adapter._child_states[child_id].event_id
    message = MessageHistoryEntry.model_validate({
        "id": "child-message-1",
        "index": 99,
        "turn_id": "child-turn-1",
        "generation_status": "complete",
        "created_at": 1,
        "updated_at": 1,
        "role": "assistant",
        "content": [{"type": "text", "text": "found it"}],
    })

    # Do
    events = await publish(
        adapter,
        StreamBatches(child_id).batch(HistoryEntryAddedEvent(entry=message)),
        session_id=child_id,
    )

    # Assert
    [added] = [event for event in events if event.method == "history/entryAdded"]
    assert added.child_session
    assert added.session_id == child_id
    assert added.event_id == before + 1
    read = await adapter.read(
        SessionReadParams(session_id=child_id, history=PageRequest(limit=100))
    )
    assert read.last_event_id == added.event_id
    assert "child-message-1" in [entry.id for entry in read.state.history or []]


@pytest.mark.asyncio
async def test_a_subagent_classification_reaches_telemetry_not_the_client(
    root: ApiAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A root whose subagent runs, a recorder for telemetry events,
        and the root as a client reads it.
    *Do*: Publish a subagent batch holding only a ``vibe.tool_classification``.
    *Assert*: One ``vibe.tool_classification`` telemetry event is sent, and the
        client sees nothing change: the batch publishes no event, a new read
        of the root and its subagent list is the same, and the next root
        update has nothing to publish either.
    """
    # Prepare
    adapter = root.adapter
    child_id = (await _spawn_child(root)).child_id
    sent: list[tuple[str, dict[str, object]]] = []

    def record(name: str, properties: dict[str, object], **_: object) -> None:
        sent.append((name, properties))

    monkeypatch.setattr(adapter._telemetry, "send_telemetry_event", record)
    read_root = SessionReadParams(
        session_id=adapter.session_id, history=PageRequest(limit=100)
    )
    classification: dict[str, Any] = {
        "type": "tool_classification",
        "tool_name": "file_system.bash",
        "verdict": "allow",
        "tier": "fast",
        "reason": "read-only",
        "outcome": "auto_approved",
        "escalated": False,
        "latency_ms": 5.0,
        "classifier_model": "mistral-small-latest",
        "turn_id": "t1",
        "call_id": "c1",
    }

    # A read waits until the stream published its bookmark, so the stream must
    # be consumed while the test reads.
    async with forwarding(root):
        before = (await adapter.read(read_root)).state

        # Do
        events = await publish(
            adapter,
            StreamBatches(child_id).batch(
                extensions=[(TOOL_CLASSIFICATION, classification)]
            ),
            session_id=child_id,
        )
        after = (await adapter.read(read_root)).state
        # The adapter publishes a root update as the difference from the last
        # state it sent, so a state the classification changed would show here.
        next_root_update = await publish(
            adapter, StreamBatches(adapter.session_id).batch()
        )

    # Assert
    assert events == []
    assert len(sent) == 1
    assert sent[0][0] == "vibe.tool_classification"
    assert sent[0][1]["tool_name"] == "file_system.bash"
    assert after.model_dump(exclude={"event_id"}) == before.model_dump(
        exclude={"event_id"}
    )
    assert [listed.id for listed in after.child_sessions] == [child_id]
    assert next_root_update == []


async def _publish_child(adapter: Any, child_id: str, *events: Any) -> None:
    await publish(adapter, StreamBatches(child_id).batch(*events), session_id=child_id)


def _executing_child(harness: ApiAdapter, turn_id: str) -> Any:
    api = harness.adapter._api_path
    assert api is not None
    children = cast(Any, api.commands.transport)._children
    for record in children.child_session_records(harness.adapter.session_id):
        child = children.live_child(harness.adapter.session_id, record.child_session_id)
        if child is not None and child.active_turn_id == turn_id:
            return child
    raise AssertionError("No live child owns the executing turn")


def _execution_metadata(
    adapter: Any,
    child_id: str,
    entry_id: str,
    *,
    model: str | None = "child-model",
    threshold: int | None = None,
    context: int | None = None,
) -> None:
    child = adapter._api_path.commands.transport._children.live_child(
        adapter.session_id, child_id
    )
    assert child is not None
    child._runtime_for_host()._execution_metadata[entry_id.removesuffix(":call")] = (
        model,
        threshold,
        context,
    )


async def _flush_child_telemetry(adapter: Any) -> None:
    assert adapter._api_path is not None
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_child_tool_telemetry_keeps_its_session_and_message_and_dedupes(
    root: ApiAdapter, telemetry_events: list[dict[str, Any]]
) -> None:
    adapter = root.adapter
    child_id = (await _spawn_child(root)).child_id
    question = MessageHistoryEntry.model_validate({
        "id": "child-question",
        "index": 20,
        "turn_id": "child-turn",
        "generation_status": "complete",
        "created_at": 1,
        "updated_at": 1,
        "role": "user",
        "content": [{"type": "text", "text": "private prompt"}],
    })
    call, result = _bash_call("isolated-call", "private command", "private output")
    call = call.model_copy(update={"index": 21, "turn_id": "child-turn"})
    result = result.model_copy(update={"index": 22, "turn_id": "child-turn"})
    await _publish_child(
        adapter,
        child_id,
        HistoryEntryAddedEvent(entry=question),
        HistoryEntryAddedEvent(entry=call),
    )
    _execution_metadata(adapter, child_id, call.id)
    before = len(telemetry_events)

    for _ in range(2):
        await _publish_child(
            adapter, child_id, HistoryEntryCompletedEvent(entry=result)
        )

    await _flush_child_telemetry(adapter)
    finished = [
        e["properties"]
        for e in telemetry_events[before:]
        if e["event_name"] == "vibe.tool_call_finished"
    ]
    assert len(finished) == 1
    assert finished[0]["session_id"] == child_id
    assert finished[0]["parent_session_id"] == adapter.session_id
    assert finished[0]["message_id"] == "child-question"
    assert finished[0]["command_environment"] == "unix"
    assert finished[0]["is_exit_nonzero"] is True
    assert finished[0]["repeat_kind"] is None
    repeat_call, repeat_result = _bash_call(
        "repeat-call", "private command", "private output"
    )
    repeat_call = repeat_call.model_copy(update={"index": 23, "turn_id": "child-turn"})
    repeat_result = repeat_result.model_copy(
        update={"index": 24, "turn_id": "child-turn"}
    )
    _execution_metadata(adapter, child_id, repeat_call.id)
    await _publish_child(
        adapter,
        child_id,
        HistoryEntryAddedEvent(entry=repeat_call),
        HistoryEntryAddedEvent(entry=repeat_result),
    )
    await _flush_child_telemetry(adapter)
    repeated = [
        e["properties"]
        for e in telemetry_events[before:]
        if e["event_name"] == "vibe.tool_call_finished"
    ]
    assert len(repeated) == 2
    assert repeated[1]["repeat_kind"] == "exact"
    await publish(
        adapter,
        StreamBatches(adapter.session_id).batch(
            HistoryEntryAddedEvent(entry=call), HistoryEntryAddedEvent(entry=result)
        ),
    )
    root_event = [
        e["properties"]
        for e in telemetry_events[before:]
        if e["event_name"] == "vibe.tool_call_finished"
    ][-1]
    assert root_event["session_id"] == adapter.session_id
    assert root_event["repeat_kind"] is None
    assert adapter._last_client_message_id != "child-question"
    assert not any(
        text in json.dumps(finished)
        for text in ("private prompt", "private command", "private output")
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True])
async def test_child_compaction_reports_its_context_and_outcome_once(
    root: ApiAdapter, telemetry_events: list[dict[str, Any]], failed: bool
) -> None:
    adapter = root.adapter
    child_id = (await _spawn_child(root)).child_id
    await _publish_child(adapter, child_id, _usage((4321, 0), (4321, 0)))
    checkpoint = CheckpointHistoryEntry(
        id="child-compaction",
        index=30,
        turn_id="child-turn",
        generation_status="complete",
        created_at=1,
        updated_at=2,
        checkpoint_kind="compaction",
        message="private summary",
        details={
            "trigger": "automatic",
            "error": {"message": "private failure"},
            "reason": "empty_summary",
        }
        if failed
        else {"trigger": "automatic"},
    )
    _execution_metadata(
        adapter, child_id, checkpoint.id, model=None, threshold=5000, context=4321
    )
    before = len(telemetry_events)
    for _ in range(2):
        await _publish_child(
            adapter,
            child_id,
            HistoryEntryAddedEvent(entry=checkpoint),
            _usage((4321, 0), None),
        )

    await _flush_child_telemetry(adapter)
    sent = telemetry_events[before:]
    triggered = [
        e["properties"]
        for e in sent
        if e["event_name"] == "vibe.auto_compact_triggered"
    ]
    assert len(triggered) == 1
    assert triggered[0]["session_id"] == child_id
    assert triggered[0]["parent_session_id"] == adapter.session_id
    assert triggered[0]["nb_context_tokens_before"] == 4321
    assert triggered[0]["status"] == ("failure" if failed else "success")
    failures = [
        e["properties"] for e in sent if e["event_name"] == "vibe.compaction_failed"
    ]
    assert len(failures) == int(failed)
    assert not any(
        text in json.dumps(sent) for text in ("private summary", "private failure")
    )

    if not failed:
        await _publish_child(adapter, child_id, _usage((9876, 0), (9876, 0)))
        await _publish_child(adapter, child_id)
        second = checkpoint.model_copy(update={"id": "second-compaction", "index": 31})
        _execution_metadata(
            adapter, child_id, second.id, model=None, threshold=10000, context=9876
        )
        await _publish_child(adapter, child_id, HistoryEntryAddedEvent(entry=second))
        await _flush_child_telemetry(adapter)
        triggered = [
            e["properties"]
            for e in telemetry_events[before:]
            if e["event_name"] == "vibe.auto_compact_triggered"
        ]
        assert [e["nb_context_tokens_before"] for e in triggered] == [4321, 9876]


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["config", "model", "parent"])
async def test_child_telemetry_never_fabricates_missing_context(
    root: ApiAdapter,
    telemetry_events: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    missing: str,
) -> None:
    adapter = root.adapter
    child_id = (await _spawn_child(root)).child_id
    api = adapter._api_path
    assert api is not None
    if missing == "parent":
        session = api._states[child_id]._session
        assert session is not None
        await _publish_child(
            adapter,
            child_id,
            SessionUpdatedEvent(
                session=session.model_copy(update={"parent_session_id": None})
            ),
        )
    before = len(telemetry_events)
    entries = _bash_call("missing-context", "private command", "private output")
    if missing != "config":
        _execution_metadata(
            adapter,
            child_id,
            entries[0].id,
            model=None if missing == "model" else "child-model",
        )
    await _publish_child(
        adapter, child_id, *(HistoryEntryAddedEvent(entry=e) for e in entries)
    )
    await _flush_child_telemetry(adapter)
    assert not [
        e
        for e in telemetry_events[before:]
        if e["event_name"] == "vibe.tool_call_finished"
    ]


@pytest.mark.asyncio
async def test_child_re_adoption_seeds_completed_effects_without_re_emitting(
    root: ApiAdapter, telemetry_events: list[dict[str, Any]]
) -> None:
    adapter = root.adapter
    child_id = (await _spawn_child(root)).child_id
    api = adapter._api_path
    assert api is not None
    call, result = _bash_call("resumed-effect", "private command", "private output")
    read, extensions = await api._read(child_id, 100)
    assert read.state.history is not None
    history = read.state.history.model_copy(
        update={"items": [*read.state.history.items, call, result]}
    )
    read = read.model_copy(
        update={"state": read.state.model_copy(update={"history": history})}
    )
    await api._adopt_child(child_id, read, extensions)
    before = len(telemetry_events)
    await _publish_child(adapter, child_id, HistoryEntryCompletedEvent(entry=result))
    await _flush_child_telemetry(adapter)
    assert not [
        e
        for e in telemetry_events[before:]
        if e["event_name"] == "vibe.tool_call_finished"
    ]

    next_call, next_result = _bash_call(
        "after-resume", "private command", "private output"
    )
    _execution_metadata(adapter, child_id, next_call.id)
    await _publish_child(
        adapter,
        child_id,
        HistoryEntryAddedEvent(entry=next_call),
        HistoryEntryAddedEvent(entry=next_result),
    )
    await _flush_child_telemetry(adapter)
    finished = [
        e["properties"]
        for e in telemetry_events[before:]
        if e["event_name"] == "vibe.tool_call_finished"
    ]
    assert len(finished) == 1
    assert finished[0]["repeat_kind"] == "exact"


@pytest.mark.asyncio
async def test_target_adoption_reports_only_what_this_process_ran_unreported(
    root: ApiAdapter, telemetry_events: list[dict[str, Any]]
) -> None:
    """*Prepare*: A followed target subagent whose history holds a bash call
        this process ran, a failed automatic compaction it ran, and an older
        call it did not run. A target Session has no execution metadata: the
        observations name what ran here.
    *Do*: Adopt that history, publish its entries again, then adopt it once
        more after the subagent was forgotten.
    *Assert*: The call and the compaction this process ran are reported once,
        with the observations' model, threshold and reason; the older call
        never is.
    """
    adapter = root.adapter
    child_id = (await _spawn_child(root)).child_id
    api = adapter._api_path
    assert api is not None
    older_call, older_result = _bash_call("older-call", "echo old", "old output")
    call, result = _bash_call("settled-call", "echo settled", "settled output")
    older_call, older_result, call, result = (
        entry.model_copy(update={"index": index, "turn_id": "child-turn"})
        for index, entry in zip(
            (68, 69, 71, 72), (older_call, older_result, call, result), strict=True
        )
    )
    question = MessageHistoryEntry.model_validate({
        "id": "child-question",
        "index": 70,
        "turn_id": "child-turn",
        "generation_status": "complete",
        "created_at": 1,
        "updated_at": 1,
        "role": "user",
        "content": [{"type": "text", "text": "child task"}],
    })
    compaction = CheckpointHistoryEntry(
        id="history:compaction-1",
        index=73,
        turn_id="child-turn",
        generation_status="complete",
        created_at=1,
        updated_at=2,
        checkpoint_kind="compaction",
        details={"outcome": "failed", "code": "invalid_compaction_summary"},
    )
    read, extensions = await api._read(child_id, 100)
    assert read.state.history is not None
    history = read.state.history.model_copy(
        update={
            "items": [
                *read.state.history.items,
                older_call,
                older_result,
                question,
                call,
                result,
                compaction,
            ]
        }
    )
    read = read.model_copy(
        update={"state": read.state.model_copy(update={"history": history})}
    )
    api.commands._on_target = True
    facts = adapter._target_facts
    facts.called(child_id, "child-model", 4321)
    facts.ran(child_id, "settled-call")
    facts.compacted(
        CompactionRecord(
            session_id=child_id,
            turn_id="child-turn",
            compaction_id="compaction-1",
            context={},
            succeeded=False,
            compaction_threshold=5000,
            reason="empty_summary",
        )
    )
    reported = {
        "vibe.tool_call_finished",
        "vibe.auto_compact_triggered",
        "vibe.compaction_failed",
    }
    before = len(telemetry_events)

    await api._adopt_child(child_id, read, extensions)
    await _flush_child_telemetry(adapter)
    sent = [e for e in telemetry_events[before:] if e["event_name"] in reported]
    await _publish_child(
        adapter,
        child_id,
        HistoryEntryCompletedEvent(entry=older_result),
        HistoryEntryCompletedEvent(entry=result),
        HistoryEntryCompletedEvent(entry=compaction),
    )
    await _flush_child_telemetry(adapter)
    api.forget_child(child_id)
    await api._adopt_child(child_id, read, extensions)
    await _flush_child_telemetry(adapter)

    assert [e for e in telemetry_events[before:] if e["event_name"] in reported] == sent
    finished = [
        e["properties"] for e in sent if e["event_name"] == "vibe.tool_call_finished"
    ]
    assert len(finished) == 1
    assert finished[0]["session_id"] == child_id
    assert finished[0]["parent_session_id"] == adapter.session_id
    assert finished[0]["message_id"] == "child-question"
    assert finished[0]["model"] == "child-model"
    triggered = [
        e["properties"]
        for e in sent
        if e["event_name"] == "vibe.auto_compact_triggered"
    ]
    assert len(triggered) == 1
    assert triggered[0]["nb_context_tokens_before"] == 4321
    assert triggered[0]["auto_compact_threshold"] == 5000
    assert triggered[0]["status"] == "failure"
    failures = [
        e["properties"] for e in sent if e["event_name"] == "vibe.compaction_failed"
    ]
    assert [f["reason"] for f in failures] == ["empty_summary"]


@pytest.mark.asyncio
@pytest.mark.parametrize("delay_first_read", [False, True])
@pytest.mark.parametrize(
    "tool", ["read_file", "run_typescript", "search_tool_functions"]
)
async def test_live_child_tool_call_reaches_the_existing_emitter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    telemetry_events: list[dict[str, Any]],
    delay_first_read: bool,
    tool: str,
) -> None:
    child_calls = 0
    root_calls = 0
    execution_model = None
    harness: ApiAdapter

    async def model(
        action: Any, _messages: Any, _tools: Any, _config: Any, **_kwargs: Any
    ) -> Any:
        nonlocal child_calls, root_calls, execution_model
        if action.turn_id is not None and action.turn_id.startswith("child-"):
            child_calls += 1
            if child_calls == 1:
                execution_model = _config.active_model.model
                assert harness is not None
                child = _executing_child(harness, action.turn_id)
                changed = replace(
                    _config,
                    active_model=replace(
                        _config.active_model, model="changed-before-emission"
                    ),
                )
                child._action_adapter.configure(changed)
                child._adapter_config = changed
                return model_answer(
                    action,
                    [
                        RustCompletionResultToolCallPart(
                            id="live-read",
                            name=tool,
                            arguments_json=json.dumps(
                                {
                                    "code": "async function main() { return await Promise.all([tools.file_system.read_file({path: 'private-missing.txt'}), tools.file_system.read_file({path: 'private-second.txt'})]); }"
                                }
                                if tool == "run_typescript"
                                else {"mode": "best_match", "query": "file_system"}
                                if tool == "search_tool_functions"
                                else {"path": "private-missing.txt"}
                            ),
                        )
                    ],
                    finish_reason="tool_call",
                )
            return model_answer(action, [RustTextContentBlock(text="child done")])
        root_calls += 1
        if root_calls == 1:
            return model_answer(
                action,
                [
                    RustCompletionResultToolCallPart(
                        id="program",
                        name="run_typescript",
                        arguments_json=json.dumps({
                            "code": spawn_only("worker", "private prompt")
                        }),
                    )
                ],
                finish_reason="tool_call",
            )
        return model_answer(action, [RustTextContentBlock(text="done")])

    monkeypatch.setattr(_local_actions, "execute_completion", model)
    async with api_adapter(
        tmp_path,
        options=SessionOptions(cwd=str(tmp_path), auto_approve=True),
        process_services=process_services,
    ) as harness:
        if delay_first_read:
            api = harness.adapter._api_path
            assert api is not None
            transport = api.commands.transport
            read = transport.read_with_extensions

            async def delayed_read(params: Any) -> Any:
                if params.session_id != harness.adapter.session_id:
                    await asyncio.sleep(0.2)
                return await read(params)

            monkeypatch.setattr(transport, "read_with_extensions", delayed_read)
        async with forwarding(harness):
            await harness.adapter.start_turn(
                TurnStartParams(
                    session_id=harness.adapter.session_id,
                    message=[TextContentBlock(text="Delegate")],
                )
            )
            async with asyncio.timeout(5):
                while len([
                    e
                    for e in telemetry_events
                    if e["event_name"] == "vibe.tool_call_finished"
                    and e["properties"].get("parent_session_id")
                    == harness.adapter.session_id
                ]) < (2 if tool == "run_typescript" else 1):
                    await asyncio.sleep(0.01)
        finished = [
            e["properties"]
            for e in telemetry_events
            if e["event_name"] == "vibe.tool_call_finished"
            and e["properties"].get("parent_session_id") == harness.adapter.session_id
        ]
        assert len(finished) == (2 if tool == "run_typescript" else 1)
        assert all(e["model"] == execution_model for e in finished)
        assert all(e["model"] != "changed-before-emission" for e in finished)
        assert all(
            e["tool_name"] == ("read_file" if tool == "run_typescript" else tool)
            for e in finished
        )
        assert finished[0]["message_id"] is not None
        assert finished[0]["session_id"] != harness.adapter.session_id
        assert "private-missing.txt" not in json.dumps(finished)


@pytest.mark.asyncio
async def test_child_emission_never_reads_config_or_changes_root_metadata(
    root: ApiAdapter,
    telemetry_events: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = root.adapter
    child_id = (await _spawn_child(root)).child_id
    api = adapter._api_path
    assert api is not None
    request = api.commands.transport.request

    async def read(method: str, params: Any, response_type: Any) -> Any:
        assert method != "app_server/session/config/read"
        return await request(method, params, response_type)

    monkeypatch.setattr(api.commands.transport, "request", read)
    entries = _bash_call("same-effect", "private command", "private output")
    _execution_metadata(adapter, child_id, entries[0].id)
    before = len(telemetry_events)
    async with asyncio.timeout(0.2):
        await _publish_child(
            adapter, child_id, *(HistoryEntryAddedEvent(entry=e) for e in entries)
        )
    _execution_metadata(adapter, child_id, entries[0].id, model="changed-after-trigger")
    await _flush_child_telemetry(adapter)
    await publish(
        adapter,
        StreamBatches(adapter.session_id).batch(
            *(HistoryEntryAddedEvent(entry=e) for e in entries)
        ),
    )
    finished = [
        e["properties"]
        for e in telemetry_events[before:]
        if e["event_name"] == "vibe.tool_call_finished"
    ]
    assert len(finished) == 2
    assert finished[0]["session_id"] == child_id
    assert finished[0]["model"] == "child-model"
    assert finished[1]["session_id"] == adapter.session_id
    assert finished[1]["model"] != "child-model"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "credential"), [(False, True), (True, False), (True, True)]
)
async def test_child_delivery_uses_the_existing_consent_and_credential_gate(
    root: ApiAdapter, monkeypatch: pytest.MonkeyPatch, enabled: bool, credential: bool
) -> None:
    adapter = root.adapter
    child_id = (await _spawn_child(root)).child_id
    client = adapter._telemetry
    config = build_test_vibe_config(enable_telemetry=enabled)
    monkeypatch.setattr(client, "_config_getter", lambda: config)
    monkeypatch.setattr(
        client, "send_telemetry_event", _original_send_telemetry_event.__get__(client)
    )
    if credential:
        monkeypatch.setenv(config.get_active_provider().api_key_env_var, "sk-test")
    else:
        monkeypatch.delenv(config.get_active_provider().api_key_env_var, raising=False)
    client._client = MagicMock()
    post = AsyncMock(return_value=MagicMock(status_code=204))
    client._client.post = post
    client._client.aclose = AsyncMock()
    entries = _bash_call("gate-test", "private command", "private output")
    _execution_metadata(adapter, child_id, entries[0].id)
    await _publish_child(
        adapter, child_id, *(HistoryEntryAddedEvent(entry=e) for e in entries)
    )
    await _flush_child_telemetry(adapter)
    await client.aclose()
    # A send that finished during the close leaves its set only on the next loop pass.
    await asyncio.sleep(0)
    assert client._pending_tasks == set()
    assert post.call_count == int(enabled and credential)
    if enabled and credential:
        assert post.call_args.kwargs["json"]["properties"]["session_id"] == child_id
        assert (
            post.call_args.kwargs["json"]["properties"]["parent_session_id"]
            == adapter.session_id
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "missing", ["context", "synthetic_zero", "invalidated", "config"]
)
async def test_child_compaction_failure_does_not_need_context_measurement(
    root: ApiAdapter,
    telemetry_events: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    missing: str,
) -> None:
    adapter = root.adapter
    child_id = (await _spawn_child(root)).child_id
    api = adapter._api_path
    assert api is not None
    if missing in {"context", "synthetic_zero"}:
        api._states[child_id]._context_usage = None
        if missing == "synthetic_zero":
            await _publish_child(adapter, child_id, _usage((4321, 0), None))
    elif missing == "invalidated":
        # context_from_public marks unmeasured context as null, even when the UI retains a gauge.
        await _publish_child(adapter, child_id, _usage((4321, 0), (4321, 0)))
        await _publish_child(adapter, child_id, _usage((4321, 0), None))
    else:
        request = api.commands.transport.request

        async def read(method: str, params: Any, response_type: Any) -> Any:
            if method == "app_server/session/config/read":
                raise RuntimeError("private config failure")
            return await request(method, params, response_type)

        monkeypatch.setattr(api.commands.transport, "request", read)
    checkpoint = CheckpointHistoryEntry(
        id="unmeasured-compaction",
        index=30,
        generation_status="complete",
        created_at=1,
        updated_at=2,
        checkpoint_kind="compaction",
        details={"trigger": "automatic", "error": {}, "reason": "empty_summary"},
    )
    before = len(telemetry_events)
    await _publish_child(adapter, child_id, HistoryEntryAddedEvent(entry=checkpoint))
    await _flush_child_telemetry(adapter)
    sent = telemetry_events[before:]
    assert [e["event_name"] for e in sent] == ["vibe.compaction_failed"]
    assert sent[0]["properties"]["session_id"] == child_id


@pytest.mark.asyncio
@pytest.mark.parametrize("measurement", [None, 9876])
async def test_fresh_child_history_preserves_the_reads_current_measurement(
    root: ApiAdapter, measurement: int | None
) -> None:
    adapter = root.adapter
    child_id = (await _spawn_child(root)).child_id
    api = adapter._api_path
    assert api is not None
    read, extensions = await api._read(child_id, 100)
    assert read.state.history is not None
    usage = _usage((9876, 0), (measurement, 0) if measurement is not None else None)
    read = read.model_copy(
        update={
            "state": read.state.model_copy(
                update={"context_tokens": measurement, "usage": usage.usage}
            )
        }
    )
    await api._adopt_child(child_id, read, extensions)
    state = api._states[child_id]
    before = state.context_usage
    checkpoint = CheckpointHistoryEntry(
        id="fresh-compaction",
        index=30,
        generation_status="complete",
        created_at=1,
        updated_at=2,
        checkpoint_kind="compaction",
        details={"trigger": "automatic"},
    )
    assert checkpoint.id not in api._child_telemetry[child_id].recorded

    state.history_projection.apply(HistoryEntryAddedEvent(entry=checkpoint))
    api._record_child_telemetry(state, state.history_projection.raw_entries)
    await _flush_child_telemetry(adapter)

    assert checkpoint.id in api._child_telemetry[child_id].recorded
    assert state.context_usage == before
    assert state.context_usage is not None
    assert context_size(state.context_usage) == (measurement or 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True])
async def test_live_child_compaction_captures_trigger_threshold_before_delivery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    telemetry_events: list[dict[str, Any]],
    failed: bool,
) -> None:
    harness: ApiAdapter
    child_calls = 0
    root_calls = 0
    threshold = None
    context = None

    async def model(
        action: Any, messages: Any, tools: Any, config: Any, **kwargs: Any
    ) -> Any:
        nonlocal child_calls, root_calls, threshold, context
        if action.turn_id is not None and action.turn_id.startswith("child-"):
            assert harness is not None
            child = _executing_child(harness, action.turn_id)
            runtime = child._runtime_for_host()
            if action.purpose == "compaction":
                if threshold is None:
                    threshold = (
                        runtime.config.settings.context.model_facts.compaction_threshold
                    )
                    context = threshold + 2
                runtime._config = runtime.config.model_copy(
                    update={
                        "settings": runtime.config.settings.model_copy(
                            update={
                                "context": runtime.config.settings.context.model_copy(
                                    update={
                                        "model_facts": runtime.config.settings.context.model_facts.model_copy(
                                            update={
                                                "compaction_threshold": threshold + 999
                                            }
                                        )
                                    }
                                )
                            }
                        )
                    }
                )
                if failed:
                    from mistralai_vibe_local_harness.protocol import (
                        RustCompletionFailedEvent,
                        RustProtocolError,
                    )

                    return RustCompletionFailedEvent(
                        action_id=action.action_id,
                        error=RustProtocolError(
                            code="test_failure",
                            message="private failure",
                            retryable=False,
                        ),
                    )
                return model_answer(
                    action, [RustTextContentBlock(text="private summary")]
                )
            child_calls += 1
            if child_calls == 1:
                limit = runtime.config.settings.context.model_facts.compaction_threshold
                reply = model_answer(
                    action,
                    [
                        RustCompletionResultToolCallPart(
                            id="compaction-read",
                            name="read_file",
                            arguments_json=json.dumps({"path": "private-missing.txt"}),
                        )
                    ],
                    finish_reason="tool_call",
                )
                return reply.model_copy(
                    update={
                        "result": reply.result.model_copy(
                            update={
                                "usage": RustTokenUsage(
                                    input_tokens=1,
                                    output_tokens=limit + 1,
                                    total_tokens=limit + 2,
                                )
                            }
                        )
                    }
                )
            return model_answer(action, [RustTextContentBlock(text="done")])
        root_calls += 1
        if root_calls == 1:
            return model_answer(
                action,
                [
                    RustCompletionResultToolCallPart(
                        id="program",
                        name="run_typescript",
                        arguments_json=json.dumps({
                            "code": spawn_only("worker", "private prompt")
                        }),
                    )
                ],
                finish_reason="tool_call",
            )
        return model_answer(action, [RustTextContentBlock(text="done")])

    monkeypatch.setattr(_local_actions, "execute_completion", model)
    async with api_adapter(
        tmp_path,
        options=SessionOptions(cwd=str(tmp_path), auto_approve=True),
        process_services=process_services,
    ) as harness:
        async with forwarding(harness):
            await harness.adapter.start_turn(
                TurnStartParams(
                    session_id=harness.adapter.session_id,
                    message=[TextContentBlock(text="Delegate")],
                )
            )
            async with asyncio.timeout(5):
                while not any(
                    e["event_name"] == "vibe.auto_compact_triggered"
                    for e in telemetry_events
                ):
                    await asyncio.sleep(0.01)
        triggered = [
            e["properties"]
            for e in telemetry_events
            if e["event_name"] == "vibe.auto_compact_triggered"
        ]
        assert len(triggered) == 1
        assert triggered[0]["auto_compact_threshold"] == threshold
        assert triggered[0]["nb_context_tokens_before"] == context
        assert triggered[0]["status"] == ("failure" if failed else "success")
        assert triggered[0]["parent_session_id"] == harness.adapter.session_id
        assert not any(
            text in json.dumps(triggered)
            for text in ("private summary", "private failure")
        )


@pytest.mark.asyncio
async def test_parallel_children_reused_tool_ids_keep_each_execution_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    telemetry_events: list[dict[str, Any]],
) -> None:
    harness: ApiAdapter
    calls: dict[str, int] = {}
    expected: dict[str, list[str]] = {}
    root_calls = 0

    async def model(
        action: Any, messages: Any, tools: Any, config: Any, **kwargs: Any
    ) -> Any:
        nonlocal root_calls
        if action.turn_id is not None and action.turn_id.startswith("child-"):
            child = _executing_child(harness, action.turn_id)
            n = calls.get(child.session_id, 0)
            calls[child.session_id] = n + 1
            if n < 2:
                expected.setdefault(child.session_id, []).append(
                    config.active_model.model
                )
                changed = replace(
                    config,
                    active_model=replace(
                        config.active_model, model=f"next-{child.session_id}-{n}"
                    ),
                )
                child._action_adapter.configure(changed)
                child._adapter_config = changed
                await asyncio.sleep(0.02 if n == 0 else 0)
                return model_answer(
                    action,
                    [
                        RustCompletionResultToolCallPart(
                            id="reused-read",
                            name="read_file",
                            arguments_json=json.dumps({"path": "missing.txt"}),
                        )
                    ],
                    finish_reason="tool_call",
                )
            return model_answer(action, [RustTextContentBlock(text="done")])
        root_calls += 1
        if root_calls == 1:
            return model_answer(
                action,
                [
                    RustCompletionResultToolCallPart(
                        id="program",
                        name="run_typescript",
                        arguments_json=json.dumps({
                            "code": spawn_two("first", "second", "Look")
                        }),
                    )
                ],
                finish_reason="tool_call",
            )
        return model_answer(action, [RustTextContentBlock(text="done")])

    monkeypatch.setattr(_local_actions, "execute_completion", model)
    async with api_adapter(
        tmp_path,
        options=SessionOptions(cwd=str(tmp_path), auto_approve=True),
        process_services=process_services,
    ) as harness:
        async with forwarding(harness):
            await harness.adapter.start_turn(
                TurnStartParams(
                    session_id=harness.adapter.session_id,
                    message=[TextContentBlock(text="Delegate")],
                )
            )
            async with asyncio.timeout(5):
                while (
                    len([
                        e
                        for e in telemetry_events
                        if e["event_name"] == "vibe.tool_call_finished"
                        and e["properties"].get("parent_session_id")
                        == harness.adapter.session_id
                    ])
                    < 4
                ):
                    await asyncio.sleep(0.01)
        finished = [
            e["properties"]
            for e in telemetry_events
            if e["event_name"] == "vibe.tool_call_finished"
            and e["properties"].get("parent_session_id") == harness.adapter.session_id
        ]
        assert len(finished) == 4
        assert len(expected) == 2
        for session_id, models in expected.items():
            assert [
                e["model"] for e in finished if e["session_id"] == session_id
            ] == models
            api = harness.adapter._api_path
            assert api is not None
            child = cast(Any, api.commands.transport)._children.live_child(
                harness.adapter.session_id, session_id
            )
            assert child is not None
            assert child._runtime_for_host()._execution_metadata == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("compaction", [False, True])
async def test_core_input_rollback_preserves_a_concurrent_execution_capture(
    root: ApiAdapter, monkeypatch: pytest.MonkeyPatch, compaction: bool
) -> None:
    from mistralai_vibe_local_harness.protocol import RustUserMessageEvent

    child_id = (await _spawn_child(root)).child_id
    child = cast(Any, root.adapter._api_path).commands.transport._children.live_child(
        root.adapter.session_id, child_id
    )
    runtime = child._runtime_for_host()
    action = next(
        a
        for a in runtime._replayed_transition.next.directives
        if getattr(a, "action", None) is not None and a.action.type == "llm_call"
    ).action
    action = action.model_copy(update={"action_id": "concurrent-execution"})
    entered = asyncio.Event()
    release = asyncio.Event()
    persist = runtime._persist_plain_core_transition
    record = runtime._store.record_core_input

    async def paused(*args: Any) -> Any:
        entered.set()
        await release.wait()
        return await persist(*args)

    def fail(*args: Any) -> None:
        raise OSError("test journal failure")

    async def steer() -> Any:
        # Production callers of ``_apply`` hold the Runtime lock.
        async with runtime._lock:
            return await runtime._apply_core_input(
                RustUserMessageEvent(
                    turn_id=action.turn_id,
                    content=[RustTextContentBlock(text="steer")],
                    mode="steer",
                )
            )

    monkeypatch.setattr(runtime, "_persist_plain_core_transition", paused)
    monkeypatch.setattr(runtime._store, "record_core_input", fail)
    pending = asyncio.create_task(steer())
    try:
        await entered.wait()
        assert runtime._lock.locked()
        if compaction:
            action = action.model_copy(
                update={
                    "purpose": "compaction",
                    "compaction_id": "concurrent-compaction",
                    "attempt": 1,
                    "trigger": "automatic",
                }
            )
        runtime._capture_execution_model(action, "model-A")
        captured = dict(runtime._execution_metadata)
    finally:
        release.set()
    with pytest.raises(OSError, match="test journal failure"):
        await pending
    if compaction:
        assert captured and runtime._execution_metadata == captured
    else:
        assert runtime._completion_models[action.action_id] == (
            action.turn_id,
            "model-A",
        )
    monkeypatch.setattr(runtime._store, "record_core_input", record)
    monkeypatch.setattr(runtime, "_persist_plain_core_transition", persist)


@pytest.mark.asyncio
async def test_child_program_pre_hook_skip_keeps_execution_model(
    root: ApiAdapter,
    monkeypatch: pytest.MonkeyPatch,
    telemetry_events: list[dict[str, Any]],
) -> None:
    from mistralai_vibe_local_harness.protocol import (
        RustHarnessHookBinding,
        RustHarnessHookToolKey,
        RustHookCompletedEvent,
        RustHookSkip,
        RustPreToolCallHookAction,
        RustPreToolCallHookResult,
        RustToolKeysHookSelector,
    )

    child_id = (await _spawn_child(root)).child_id
    api = root.adapter._api_path
    assert api is not None
    child = cast(Any, api.commands.transport)._children.live_child(
        root.adapter.session_id, child_id
    )
    runtime = child._runtime_for_host()
    held_model = cast(_RootSpawnsHeldChild, _local_actions.execute_completion)
    held_model.release.set()
    async with asyncio.timeout(5):
        while child.has_turn_work:
            await asyncio.sleep(0.01)
    binding = RustHarnessHookBinding(
        id="skip-read",
        point="pre_tool_call",
        order=1000000,
        selector=RustToolKeysHookSelector(
            tool_keys=[
                RustHarnessHookToolKey(
                    target="filesystem", qualified_name="file_system.read_file"
                )
            ]
        ),
    )
    await runtime.reconfigure_capabilities(
        runtime.config.capabilities.model_copy(
            update={
                "hook_bindings": [*runtime.config.capabilities.hook_bindings, binding]
            }
        )
    )
    execute = runtime._execute_action
    skipped = []

    async def hook(action: Any) -> Any:
        if (
            isinstance(action, RustPreToolCallHookAction)
            and "skip-read" in action.hook_binding_ids
        ):
            skipped.append(action.input.tool_call.call_id)
            return RustHookCompletedEvent(
                action_id=action.action_id,
                result=RustPreToolCallHookResult(
                    output=RustHookSkip(
                        reason=[RustTextContentBlock(text="policy skip")]
                    )
                ),
            )
        return await execute(action)

    runtime.configure_action_executor(hook)
    calls = 0

    async def model(
        action: Any, messages: Any, tools: Any, config: Any, **kwargs: Any
    ) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            return model_answer(
                action,
                [
                    RustCompletionResultToolCallPart(
                        id="program:with:colons",
                        name="run_typescript",
                        arguments_json=json.dumps({
                            "code": "async function main() { return await tools.file_system.read_file({path: 'missing.txt'}); }"
                        }),
                    )
                ],
                finish_reason="tool_call",
            )
        return model_answer(action, [RustTextContentBlock(text="done")])

    monkeypatch.setattr(_local_actions, "execute_completion", model)
    expected_model = child._action_adapter._config.active_model.model
    before = len(telemetry_events)
    from mistralai_vibe_local_harness.protocol import RustUserMessageEvent

    async with forwarding(root):
        await runtime.command(
            client_command_id="hooked-child",
            method="turn/start",
            params={"text": "again"},
            command=RustUserMessageEvent(
                turn_id="hooked-turn",
                content=[RustTextContentBlock(text="again")],
                mode="queue",
            ),
            response_factory=lambda _: {},
        )
        async with asyncio.timeout(5):
            while not any(
                e["event_name"] == "vibe.tool_call_finished"
                and e["properties"].get("session_id") == child_id
                for e in telemetry_events[before:]
            ):
                await asyncio.sleep(0.01)
    finished = [
        e["properties"]
        for e in telemetry_events[before:]
        if e["event_name"] == "vibe.tool_call_finished"
        and e["properties"].get("session_id") == child_id
    ]
    # Producer: Core execution.rs::typescript_execution_id and code_mode/v8.rs::__operationId.
    assert len(skipped) == 1
    assert len(finished) == 1
    assert finished[0]["model"] == expected_model
    assert finished[0]["status"] == "skipped"


@pytest.mark.asyncio
async def test_program_shaped_top_level_id_does_not_borrow_parent_model(
    root: ApiAdapter,
) -> None:
    from mistralai_vibe_local_harness.protocol import (
        RustProtocolError,
        RustRunningTurn,
        RustRuntimeBuiltinToolCall,
        RustSessionTransition,
        RustToolFailureResult,
        RustToolResultCommittedObservation,
    )

    child_id = (await _spawn_child(root)).child_id
    api = root.adapter._api_path
    assert api is not None
    child = cast(Any, api.commands.transport)._children.live_child(
        root.adapter.session_id, child_id
    )
    runtime = child._runtime_for_host()
    turn_id = child.active_turn_id
    runtime._pending_tool_models[(turn_id, "program")] = "model-A"
    call_id = "typescript:3:program:0:tool:0"
    # The provider owns call IDs, but only Core's programmatic action identity authorizes decoding their spelling.
    transition = RustSessionTransition(
        protocol_version=1,
        input_id=1,
        next=runtime._replayed_transition.next,
        turn=RustRunningTurn(turn_id=turn_id),
        observations=[
            RustToolResultCommittedObservation(
                turn_id=turn_id,
                action_id="top-level-action",
                call_id=call_id,
                call=RustRuntimeBuiltinToolCall(
                    name="file_system.read_file", arguments={"path": "missing.txt"}
                ),
                result=RustToolFailureResult(
                    content=[],
                    error=RustProtocolError(
                        code="tool_skipped", message="skipped", retryable=False
                    ),
                ),
            )
        ],
    )
    update = runtime._projector.apply(transition, observed_at=1)
    runtime._capture_tool_metadata(update)
    assert runtime._execution_metadata == {}


@pytest.mark.asyncio
async def test_reused_child_program_without_capture_does_not_inherit_old_model(
    root: ApiAdapter,
    telemetry_events: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.app_server._unified_harness_backend_adapter import _terminal_tool_effect

    child_id = (await _spawn_child(root)).child_id
    api = root.adapter._api_path
    assert api is not None
    read, extensions = await api._read(child_id, 100)
    await api._adopt_child(child_id, read, extensions)
    state = api._states[child_id]
    recorded = set(api._child_telemetry[child_id].recorded)
    child = cast(Any, api.commands.transport)._children.live_child(
        root.adapter.session_id, child_id
    )
    runtime = child._runtime_for_host()
    pending = next(
        a.action
        for a in runtime._replayed_transition.next.directives
        if getattr(a, "action", None) is not None and a.action.type == "llm_call"
    )
    # The child's own driver records this call's model when it sends the call, then waits
    # in the held model. Wait for that record, so it is not written again after the pop
    # below. The held call is released at the end, as the root's close waits on it.
    held_model = cast(_RootSpawnsHeldChild, _local_actions.execute_completion)
    while pending.action_id not in runtime._completion_models:
        await asyncio.sleep(0.01)
    try:
        runtime._pending_tool_models[(pending.turn_id, "program")] = "old-model-A"
        runtime._active_tool_models[(pending.turn_id, "program")] = "old-model-A"
        runtime._completion_models.pop(pending.action_id, None)
        event = model_answer(
            pending,
            [
                RustCompletionResultToolCallPart(
                    id="program",
                    name="run_typescript",
                    arguments_json=json.dumps({
                        "code": "async function main() { return await tools.file_system.read_file({path: 'missing.txt'}); }"
                    }),
                )
            ],
            finish_reason="tool_call",
        )
        before = len(telemetry_events)

        async with runtime._lock:
            transition = await runtime._apply_core_input(event)
        assert (pending.turn_id, "program") not in runtime._pending_tool_models
        assert (pending.turn_id, "program") not in runtime._active_tool_models

        async def answer(action: Any, *args: Any, **kwargs: Any) -> Any:
            return model_answer(action, [RustTextContentBlock(text="done")])

        monkeypatch.setattr(_local_actions, "execute_completion", answer)
        await runtime.drive_transition(transition)
        read, extensions = await api._read(child_id, 100)
        state.reset(read, extensions)
        entries = state.history_projection.raw_entries
        fresh_tools = [
            tool
            for entry in entries
            if (tool := _terminal_tool_effect(entry)) is not None
            and tool.effect_id not in recorded
        ]
        api._record_child_telemetry(state, entries)
        await _flush_child_telemetry(root.adapter)

        assert [tool.tool_name for tool in fresh_tools] == ["read_file"]
        assert {tool.effect_id for tool in fresh_tools} <= api._child_telemetry[
            child_id
        ].recorded
        assert not [
            e
            for e in telemetry_events[before:]
            if e["event_name"] == "vibe.tool_call_finished"
            and e["properties"].get("session_id") == child_id
        ]
    finally:
        held_model.release.set()


@pytest.mark.asyncio
async def test_restored_fork_does_not_install_child_execution_capture(
    tmp_path: Path,
) -> None:
    from mistralai_vibe_local_harness.session_protocol import SessionStartParams
    from mistralai_vibe_local_harness.vibe import (
        LocalRuntimeAdapterConfig,
        UnifiedHarnessSessionBackendHost,
    )
    from mistralai_vibe_local_harness.vibe._host import _core_config

    host = UnifiedHarnessSessionBackendHost(tmp_path / "fork-sessions")
    host.configure_runtime(
        _core_config("fork-template"), LocalRuntimeAdapterConfig.at(cwd=tmp_path)
    )
    source = await host.start(SessionStartParams(history_limit=10))
    fork = (await host.fork(source.session_id, history_limit=10)).session
    fork_id = fork.session_id
    await host.close_session(cast(Any, fork))
    restored = await host.resume(fork_id, history_limit=10)
    try:
        runtime = restored._runtime_for_host()
        assert runtime.identity.kind == "fork"
        assert restored.parent_session_id == source.session_id
        assert restored._action_adapter is not None
        assert restored._action_adapter._model_execution_sink is None
        from mistralai_vibe_local_harness.protocol import (
            RustActionsNextAction,
            RustCompactingTurn,
            RustDispatchActionDirective,
            RustLLMCallAction,
            RustModelInputUpdate,
            RustModelMessageReplace,
            RustModelToolCatalogKeep,
            RustSessionTransition,
        )

        action = RustLLMCallAction(
            action_id="fork-compaction",
            turn_id=None,
            purpose="compaction",
            compaction_id="fork-compaction",
            attempt=1,
            trigger="manual",
            iteration=0,
            max_iterations=1,
            model_input=RustModelInputUpdate(
                messages=RustModelMessageReplace(messages=[]),
                tool_catalog=RustModelToolCatalogKeep(revision=0),
            ),
        )
        transition = RustSessionTransition(
            protocol_version=1,
            input_id=1,
            turn=RustCompactingTurn(trigger="manual"),
            next=RustActionsNextAction(
                directives=[RustDispatchActionDirective(action=action)]
            ),
            observations=[],
        )
        runtime._capture_compaction_metadata(transition)
        assert runtime._execution_metadata == {}
    finally:
        await host.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("compaction", "replay"), [(False, False), (True, False), (True, True)]
)
@pytest.mark.parametrize("fast", [False, True])
async def test_child_model_execution_is_recaptured_after_real_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    telemetry_events: list[dict[str, Any]],
    compaction: bool,
    replay: bool,
    fast: bool,
) -> None:
    from tests.app_server._session_api_harness import api_host
    from vibe.app_server.protocol import SessionResumeParams, SessionStartParams

    initial = _RootSpawnsHeldChild()
    compaction_entered = asyncio.Event()
    initial_child_calls = 0

    async def first_model(
        action: Any, messages: Any, tools: Any, config: Any, **kwargs: Any
    ) -> Any:
        nonlocal initial_child_calls
        if (
            compaction
            and action.turn_id is not None
            and action.turn_id.startswith("child-")
        ):
            if action.purpose == "compaction":
                compaction_entered.set()
                await initial.release.wait()
            initial_child_calls += 1
            if initial_child_calls == 1:
                reply = model_answer(
                    action,
                    [
                        RustCompletionResultToolCallPart(
                            id="pre-compaction",
                            name="read_file",
                            arguments_json=json.dumps({"path": "missing.txt"}),
                        )
                    ],
                    finish_reason="tool_call",
                )
                return reply.model_copy(
                    update={
                        "result": reply.result.model_copy(
                            update={
                                "usage": RustTokenUsage(
                                    input_tokens=1,
                                    output_tokens=400001,
                                    total_tokens=400002,
                                )
                            }
                        )
                    }
                )
            return model_answer(action, [RustTextContentBlock(text="done")])
        return await initial(action, messages, tools, config, **kwargs)

    monkeypatch.setattr(_local_actions, "execute_completion", first_model)
    host = await api_host(
        tmp_path,
        SessionOptions(cwd=str(tmp_path), auto_approve=True),
        process_services=process_services,
    )
    started = await host.start(
        SessionStartParams(
            agent_config=SessionOptions(cwd=str(tmp_path), auto_approve=True)
        )
    )
    adapter = cast(Any, started.backend)
    subscription = await adapter.subscribe(
        SessionReadParams(session_id=adapter.session_id, history=PageRequest(limit=100))
    )
    harness = ApiAdapter(
        host, adapter, subscription, subscription.events, adapter._session
    )
    child_id = (await _spawn_child(harness)).child_id
    if compaction:
        async with forwarding(harness):
            async with asyncio.timeout(5):
                await compaction_entered.wait()
        if replay:
            child = cast(
                Any, adapter._api_path
            ).commands.transport._children.live_child(adapter.session_id, child_id)
            runtime = child._runtime_for_host()
            action = next(
                d.action
                for d in runtime._replayed_transition.next.directives
                if getattr(d, "action", None) is not None
                and d.action.purpose == "compaction"
            )
            runtime._store.record_action_result(
                action.action_id,
                model_answer(
                    action, [RustTextContentBlock(text="saved summary")]
                ).model_dump(mode="json"),
            )
    await cast(Any, subscription.events).aclose()
    await host.shutdown()

    resumed_harness = None
    resumed_ready = asyncio.Event()
    calls = 0
    executed = None
    threshold = None

    async def model(
        action: Any, messages: Any, tools: Any, config: Any, **kwargs: Any
    ) -> Any:
        nonlocal calls, executed, threshold
        if action.turn_id is not None and action.turn_id.startswith("child-"):
            calls += 1
            if calls == 1:
                executed = config.active_model.model
                if not fast:
                    await resumed_ready.wait()
                assert second is not None
                if fast:
                    if action.purpose == "compaction":
                        threshold = 400000
                        return model_answer(
                            action, [RustTextContentBlock(text="summary")]
                        )
                    return model_answer(
                        action,
                        [
                            RustCompletionResultToolCallPart(
                                id="resumed-read",
                                name="read_file",
                                arguments_json=json.dumps({"path": "missing.txt"}),
                            )
                        ],
                        finish_reason="tool_call",
                    )
                assert resumed_harness is not None
                child = _executing_child(resumed_harness, action.turn_id)
                if action.purpose == "compaction":
                    runtime = child._runtime_for_host()
                    threshold = (
                        runtime.config.settings.context.model_facts.compaction_threshold
                    )
                    runtime._config = runtime.config.model_copy(
                        update={
                            "settings": runtime.config.settings.model_copy(
                                update={
                                    "context": runtime.config.settings.context.model_copy(
                                        update={
                                            "model_facts": runtime.config.settings.context.model_facts.model_copy(
                                                update={
                                                    "compaction_threshold": threshold
                                                    + 999
                                                }
                                            )
                                        }
                                    )
                                }
                            )
                        }
                    )
                    return model_answer(action, [RustTextContentBlock(text="summary")])
                changed = replace(
                    config,
                    active_model=replace(
                        config.active_model, model="changed-after-resumed-execution"
                    ),
                )
                child._action_adapter.configure(changed)
                child._adapter_config = changed
                return model_answer(
                    action,
                    [
                        RustCompletionResultToolCallPart(
                            id="resumed-read",
                            name="read_file",
                            arguments_json=json.dumps({"path": "missing.txt"}),
                        )
                    ],
                    finish_reason="tool_call",
                )
            return model_answer(action, [RustTextContentBlock(text="done")])
        return model_answer(action, [RustTextContentBlock(text="root done")])

    monkeypatch.setattr(_local_actions, "execute_completion", model)
    second = await api_host(
        tmp_path,
        SessionOptions(cwd=str(tmp_path), auto_approve=True),
        process_services=process_services,
    )
    before = len(telemetry_events)
    try:
        resumed = await second.resume(
            SessionResumeParams(
                session_id=adapter.session_id,
                agent_config=SessionOptions(cwd=str(tmp_path), auto_approve=True),
            )
        )
        backend = cast(Any, resumed.backend)
        if fast:
            async with asyncio.timeout(5):
                while True:
                    live = cast(Any, second)._host.live_child(
                        adapter.session_id, child_id
                    )
                    if live is not None and live.active_turn_id is None:
                        break
                    await asyncio.sleep(0.01)
        subscription = await backend.subscribe(
            SessionReadParams(
                session_id=backend.session_id, history=PageRequest(limit=100)
            )
        )
        resumed_harness = ApiAdapter(
            second, backend, subscription, subscription.events, backend._session
        )
        resumed_ready.set()
        async with forwarding(resumed_harness):
            if replay:
                async with asyncio.timeout(5):
                    while (
                        child_id not in backend._child_states
                        and child_id not in backend._child_listings
                    ) or (
                        child_id in backend._child_states
                        and backend._child_states[child_id].session.status.type
                        == "running"
                    ):
                        await asyncio.sleep(0.01)
                assert threshold is None
                assert not any(
                    e["event_name"] == "vibe.auto_compact_triggered"
                    and e["properties"].get("session_id") == child_id
                    for e in telemetry_events[before:]
                )
                return
            async with asyncio.timeout(5):
                while not any(
                    e["event_name"]
                    == (
                        "vibe.auto_compact_triggered"
                        if compaction
                        else "vibe.tool_call_finished"
                    )
                    and e["properties"].get("session_id") == child_id
                    for e in telemetry_events[before:]
                ):
                    await asyncio.sleep(0.01)
        finished = [
            e["properties"]
            for e in telemetry_events[before:]
            if e["event_name"]
            == (
                "vibe.auto_compact_triggered"
                if compaction
                else "vibe.tool_call_finished"
            )
            and e["properties"].get("session_id") == child_id
        ]
        assert len(finished) == 1
        if compaction:
            assert finished[0]["auto_compact_threshold"] == threshold
            assert finished[0]["nb_context_tokens_before"] == 400002
        else:
            assert finished[0]["model"] == executed
            assert finished[0]["model"] != "changed-after-resumed-execution"
    finally:
        await second.shutdown()


@pytest.mark.asyncio
async def test_existing_tool_entry_accepts_a_new_execution_capture(
    root: ApiAdapter,
) -> None:
    from mistralai_vibe_local_harness.protocol import RustLLMCallAction

    child_id = (await _spawn_child(root)).child_id
    api = root.adapter._api_path
    assert api is not None
    child = cast(Any, api.commands.transport)._children.live_child(
        root.adapter.session_id, child_id
    )
    runtime = child._runtime_for_host()
    action = next(
        d.action
        for d in runtime._replayed_transition.next.directives
        if getattr(d, "action", None) is not None
        and isinstance(d.action, RustLLMCallAction)
    )
    event = model_answer(
        action,
        [
            RustCompletionResultToolCallPart(
                id="resumed-existing",
                name="read_file",
                arguments_json=json.dumps({"path": "missing.txt"}),
            )
        ],
        finish_reason="tool_call",
    )
    async with runtime._lock:
        transition = await runtime._apply_core_input(event)
    while True:
        tool = next(
            d.action
            for d in transition.next.directives
            if getattr(d, "action", None) is not None
        )
        if tool.type == "runtime_builtin_tool_call":
            break
        result = await runtime._resolve_action(tool, recovering=False)
        async with runtime._lock:
            transition = await runtime._apply_core_input(result)
    await runtime._ensure_action_started(tool)
    runtime._execution_metadata.clear()
    runtime._pending_tool_models[(tool.turn_id, tool.call_id)] = (
        "resumed-execution-model"
    )
    await runtime._ensure_action_started(tool)
    assert [metadata[0] for metadata in runtime._execution_metadata.values()] == [
        "resumed-execution-model"
    ]


@pytest.mark.asyncio
async def test_lazy_registration_after_missed_baseline_seeds_old_compaction_failure(
    root: ApiAdapter, telemetry_events: list[dict[str, Any]]
) -> None:
    adapter = root.adapter
    child_id = (await _spawn_child(root)).child_id
    api = adapter._api_path
    assert api is not None
    read, extensions = await api._read(child_id, 100)
    assert read.state.history is not None
    old = CheckpointHistoryEntry(
        id="old-failure",
        index=50,
        generation_status="complete",
        created_at=1,
        updated_at=2,
        checkpoint_kind="compaction",
        details={"trigger": "automatic", "error": {}, "reason": "empty_summary"},
    )
    live = old.model_copy(update={"id": "new-execution-failure", "index": 51})
    read = read.model_copy(
        update={
            "state": read.state.model_copy(
                update={
                    "history": read.state.history.model_copy(
                        update={"items": [*read.state.history.items, old, live]}
                    )
                }
            )
        }
    )
    api._child_telemetry.pop(child_id)
    adapter._child_states.pop(child_id)
    _execution_metadata(
        adapter, child_id, live.id, model=None, threshold=5000, context=4321
    )
    streams = MagicMock()

    async def add_child(_child_id: str, adopt: Any) -> Any:
        await adopt((read, extensions))
        return read, extensions

    streams.add_child = add_child
    before = len(telemetry_events)
    await api._subagent_registered(streams, child_id)
    sent = telemetry_events[before:]
    assert [e["event_name"] for e in sent] == [
        "vibe.auto_compact_triggered",
        "vibe.compaction_failed",
    ]
    assert sent[0]["properties"]["nb_context_tokens_before"] == 4321
    assert {old.id, live.id} <= api._child_telemetry[child_id].recorded
    await _publish_child(
        adapter,
        child_id,
        HistoryEntryCompletedEvent(entry=old),
        HistoryEntryCompletedEvent(entry=live),
    )
    assert telemetry_events[before:] == sent


@pytest.mark.asyncio
async def test_child_compaction_capture_does_not_read_lazy_history_chunks(
    root: ApiAdapter,
) -> None:
    from mistralai_vibe_local_harness.protocol import (
        RustActionsNextAction,
        RustDispatchActionDirective,
        RustLLMCallAction,
    )
    from mistralai_vibe_local_harness.vibe._history import (
        HistoryEntries,
        StoredHistoryChunk,
        counting_history_chunk_reads,
        entry_skeleton,
    )

    child_id = (await _spawn_child(root)).child_id
    api = root.adapter._api_path
    assert api is not None
    child = cast(Any, api.commands.transport)._children.live_child(
        root.adapter.session_id, child_id
    )
    runtime = child._runtime_for_host()
    state = runtime._projector.projection.snapshot
    action = next(
        d.action
        for d in runtime._replayed_transition.next.directives
        if getattr(d, "action", None) is not None
        and isinstance(d.action, RustLLMCallAction)
    )
    action = action.model_copy(
        update={
            "purpose": "compaction",
            "compaction_id": "lazy-compaction",
            "attempt": 1,
            "trigger": "automatic",
        }
    )
    stored = [
        [
            {
                "id": f"old-{index}",
                "type": "message",
                "role": "user",
                "turnId": "old-turn",
                "generationStatus": "completed",
                "createdAt": 1,
                "updatedAt": 1,
            }
        ]
        for index in range(3)
    ]
    chunks = tuple(
        StoredHistoryChunk(
            sha256=f"chunk-{index}",
            skeleton=tuple(entry_skeleton(entry) for entry in entries),
            reader=lambda _sha, entries=entries: entries,
        )
        for index, entries in enumerate(stored)
    )
    entries = HistoryEntries(chunks, state.history.entries)
    runtime._projector._projection = runtime._projector.projection.model_copy(
        update={
            "snapshot": state.model_copy(
                update={
                    "history": state.history.model_copy(update={"entries": entries})
                }
            )
        }
    )
    transition = runtime._replayed_transition.model_copy(
        update={
            "next": RustActionsNextAction(
                directives=[RustDispatchActionDirective(action=action)]
            )
        }
    )
    with counting_history_chunk_reads() as reads:
        runtime._capture_compaction_metadata(transition)
    assert reads == []
    assert "checkpoint-compaction-lazy-compaction" in runtime._execution_metadata


@pytest.mark.asyncio
async def test_direct_path_child_disables_tool_and_compaction_execution_capture(
    root: ApiAdapter,
) -> None:
    from mistralai_vibe_local_harness.protocol import (
        RustActionsNextAction,
        RustDispatchActionDirective,
    )
    from mistralai_vibe_local_harness.vibe import UnifiedHarnessSessionBackend

    child_id = (await _spawn_child(root)).child_id
    api = root.adapter._api_path
    assert api is not None
    child = cast(Any, api.commands.transport)._children.live_child(
        root.adapter.session_id, child_id
    )
    runtime = child._runtime_for_host()
    assert child.adapter_config is not None
    direct = UnifiedHarnessSessionBackend(
        child_id,
        child.public_session.created_at,
        runtime=runtime,
        state=child._state_for_host(),
        action_adapter=_local_actions._LocalActionState(
            replace(child.adapter_config, session_api=False),
            None,
            None,
            _local_actions.HookHandlers(),
            session_id=child_id,
        ),
        adapter_config=replace(child.adapter_config, session_api=False),
    )
    assert direct.adapter_config is not None and not direct.adapter_config.session_api
    action = next(
        d.action
        for d in runtime._replayed_transition.next.directives
        if getattr(d, "action", None) is not None and d.action.type == "llm_call"
    )
    runtime._capture_execution_model(action, "must-not-be-retained")
    runtime._pending_tool_models[(action.turn_id, "direct-tool")] = "stale-model"
    runtime._capture_tool_execution("direct-tool", action.turn_id, "direct-tool", None)
    compaction = action.model_copy(
        update={
            "purpose": "compaction",
            "compaction_id": "direct-compaction",
            "attempt": 1,
            "trigger": "automatic",
        }
    )
    runtime._capture_execution_model(compaction, "must-not-be-retained")
    runtime._capture_compaction_execution(compaction)
    runtime._capture_compaction_metadata(
        runtime._replayed_transition.model_copy(
            update={
                "next": RustActionsNextAction(
                    directives=[RustDispatchActionDirective(action=compaction)]
                )
            }
        )
    )
    assert runtime._execution_metadata == {}
    assert runtime._completion_models == {}
    assert direct._action_adapter is not None
    assert direct._action_adapter._model_execution_sink is None


@pytest.mark.asyncio
async def test_unsubscribed_child_execution_metadata_keeps_only_recent_budget(
    root: ApiAdapter,
) -> None:
    child_id = (await _spawn_child(root)).child_id
    api = root.adapter._api_path
    assert api is not None
    child = cast(Any, api.commands.transport)._children.live_child(
        root.adapter.session_id, child_id
    )
    runtime = child._runtime_for_host()
    action = next(
        d.action
        for d in runtime._replayed_transition.next.directives
        if getattr(d, "action", None) is not None and d.action.type == "llm_call"
    )
    await cast(Any, root.events).aclose()
    expected = {}
    for index in range(1_100):
        if index % 2:
            entry_id = f"checkpoint-compaction-budget-{index}"
            runtime._capture_compaction_execution(
                action.model_copy(
                    update={"purpose": "compaction", "compaction_id": f"budget-{index}"}
                )
            )
        else:
            entry_id = f"budget-tool-{index}"
            runtime._pending_tool_models[(action.turn_id, entry_id)] = f"model-{index}"
            runtime._capture_tool_execution(entry_id, action.turn_id, entry_id, None)
        expected[entry_id] = runtime._execution_metadata[entry_id]
        assert len(runtime._execution_metadata) <= 1_000
    assert list(runtime._execution_metadata.items()) == list(expected.items())[-1_000:]
    assert runtime._execution_metadata["budget-tool-1098"] == ("model-1098", None, None)
    assert (
        runtime._execution_metadata["checkpoint-compaction-budget-1099"][1]
        == runtime.config.settings.context.model_facts.compaction_threshold
    )
    assert child._execution_metadata is runtime._execution_metadata
    first_id = next(iter(runtime._execution_metadata))
    first_capture = runtime._execution_metadata[first_id]
    runtime._retain_execution_metadata(first_id, ("later-model", 1, 2))
    assert runtime._execution_metadata[first_id] == first_capture
    assert next(iter(runtime._execution_metadata)) == first_id
    assert len(runtime._execution_metadata) == 1_000


@pytest.mark.asyncio
async def test_execution_rollback_keeps_the_session_retained_map_identity(
    root: ApiAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mistralai_vibe_local_harness.protocol import RustUserMessageEvent

    child_id = (await _spawn_child(root)).child_id
    api = root.adapter._api_path
    assert api is not None
    child = cast(Any, api.commands.transport)._children.live_child(
        root.adapter.session_id, child_id
    )
    runtime = child._runtime_for_host()
    retained = runtime._execution_metadata
    action = next(
        d.action
        for d in runtime._replayed_transition.next.directives
        if getattr(d, "action", None) is not None and d.action.type == "llm_call"
    ).model_copy(update={"purpose": "compaction", "compaction_id": "during-rollback"})
    entered = asyncio.Event()
    release = asyncio.Event()
    persist = runtime._persist_plain_core_transition

    async def paused(*args: Any) -> Any:
        entered.set()
        await release.wait()
        return await persist(*args)

    def fail(*args: Any) -> None:
        raise OSError("test journal failure")

    async def steer() -> Any:
        # Production callers of ``_apply`` hold the Runtime lock.
        async with runtime._lock:
            return await runtime._apply_core_input(
                RustUserMessageEvent(
                    turn_id=action.turn_id,
                    content=[RustTextContentBlock(text="steer")],
                    mode="steer",
                )
            )

    with monkeypatch.context() as patched:
        patched.setattr(runtime, "_persist_plain_core_transition", paused)
        patched.setattr(runtime._store, "record_core_input", fail)
        pending = asyncio.create_task(steer())
        try:
            await entered.wait()
            assert runtime._lock.locked()
            runtime._capture_execution_model(action, "compaction-model")
        finally:
            release.set()
        with pytest.raises(OSError, match="test journal failure"):
            await pending
    assert runtime._execution_metadata is retained
    assert child._execution_metadata is retained
    metadata = retained["checkpoint-compaction-during-rollback"]
    assert (
        child._take_execution_metadata("checkpoint-compaction-during-rollback")
        == metadata
    )
    assert "checkpoint-compaction-during-rollback" not in retained


@pytest.mark.asyncio
async def test_cached_child_metadata_lookup_never_reads_host_references(
    root: ApiAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    child_id = (await _spawn_child(root)).child_id
    api = root.adapter._api_path
    assert api is not None
    transport = cast(Any, api.commands.transport)
    assert child_id in transport._child_transports
    _execution_metadata(root.adapter, child_id, "cached-tool", model="executed-model")
    references = MagicMock(
        side_effect=AssertionError("host reference lookup reads disk")
    )
    live = MagicMock(side_effect=AssertionError("cached child must not be reloaded"))
    with monkeypatch.context() as patched:
        patched.setattr(transport._children, "references_child", references)
        patched.setattr(transport._children, "live_child", live)
        assert transport._take_execution_metadata(child_id, "cached-tool") == (
            "executed-model",
            None,
            None,
        )
        assert transport._take_execution_metadata(child_id, "cached-tool") is None
    references.assert_not_called()
    live.assert_not_called()
    with monkeypatch.context() as patched:
        patched.setattr(transport, "_children", None)
        assert transport._take_execution_metadata("absent-child", "entry") is None
    unknown = MagicMock(return_value=None)
    with monkeypatch.context() as patched:
        patched.setattr(transport._children, "live_child", unknown)
        patched.setattr(transport._children, "references_child", references)
        assert transport._take_execution_metadata("absent-child", "entry") is None
    unknown.assert_called_once_with(root.adapter.session_id, "absent-child")
    references.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["adoption", "batch"])
@pytest.mark.parametrize("fault", ["lookup", "emitter"])
async def test_optional_child_telemetry_fault_cannot_stop_adoption_or_delivery(
    root: ApiAdapter, monkeypatch: pytest.MonkeyPatch, boundary: str, fault: str
) -> None:
    adapter = root.adapter
    child_id = (await _spawn_child(root)).child_id
    api = adapter._api_path
    assert api is not None
    read, extensions = await api._read(child_id, 100)
    call, result = _bash_call("optional-fault", "private command", "private output")
    failed = MagicMock(side_effect=RuntimeError("optional telemetry failed"))
    with monkeypatch.context() as patched:
        if fault == "lookup":
            patched.setattr(api.commands.transport, "_take_execution_metadata", failed)
        else:
            _execution_metadata(adapter, child_id, call.id)
            patched.setattr(
                type(adapter._session_telemetry), "record_tool_call_finished", failed
            )
        if boundary == "adoption":
            assert read.state.history is not None
            read = read.model_copy(
                update={
                    "state": read.state.model_copy(
                        update={
                            "history": read.state.history.model_copy(
                                update={
                                    "items": [*read.state.history.items, call, result]
                                }
                            )
                        }
                    )
                }
            )
            api._child_telemetry.pop(child_id)
            adapter._child_states.pop(child_id)
            await api._adopt_child(child_id, read, extensions)
            assert call.id.removesuffix(":call") in [
                entry.id for entry in adapter._child_states[child_id].history or []
            ]
        else:
            events = await publish(
                adapter,
                StreamBatches(child_id).batch(
                    HistoryEntryAddedEvent(entry=call),
                    HistoryEntryCompletedEvent(entry=result),
                ),
                session_id=child_id,
            )
            assert any(
                event.method == "history/entryAdded" and event.session_id == child_id
                for event in events
            )
            assert all(
                event.child_session for event in events if event.session_id == child_id
            )
            assert call.id.removesuffix(":call") in [
                entry.id for entry in adapter._child_states[child_id].history or []
            ]
    failed.assert_called_once()


@pytest.mark.asyncio
async def test_followed_child_execution_facts_survive_close_before_stream_drain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    telemetry_events: list[dict[str, Any]],
) -> None:
    import gc
    import weakref

    from mistralai_vibe_local_harness.vibe._host import (
        _integration_group_names,
        _own_tool_groups,
    )
    from mistralai_vibe_local_harness.vibe._mcp_models import MCPDescriptorCachePolicy
    from mistralai_vibe_local_harness.vibe._mcp_runtime import MCPRuntime
    from mistralai_vibe_local_harness.vibe._subagents._host import ChildSessionHandle

    release = asyncio.Event()
    root_calls = 0
    child_calls = 0
    executed_model = None
    threshold = None
    context = None
    harness: ApiAdapter

    async def model(
        action: Any, _messages: Any, _tools: Any, config: Any, **_kwargs: Any
    ) -> Any:
        nonlocal root_calls, child_calls, executed_model, threshold, context
        if action.turn_id is not None and action.turn_id.startswith("child-"):
            if action.purpose == "compaction":
                return model_answer(
                    action, [RustTextContentBlock(text="private summary")]
                )
            child_calls += 1
            if child_calls == 1:
                await release.wait()
                child = _executing_child(harness, action.turn_id)
                threshold = child._runtime_for_host().config.settings.context.model_facts.compaction_threshold
                context = threshold + 2
                executed_model = config.active_model.model
                reply = model_answer(
                    action,
                    [
                        RustCompletionResultToolCallPart(
                            id="before-close",
                            name="read_file",
                            arguments_json=json.dumps({"path": "missing.txt"}),
                        )
                    ],
                    finish_reason="tool_call",
                )
                return reply.model_copy(
                    update={
                        "result": reply.result.model_copy(
                            update={
                                "usage": RustTokenUsage(
                                    input_tokens=1,
                                    output_tokens=threshold + 1,
                                    total_tokens=context,
                                )
                            }
                        )
                    }
                )
            return model_answer(action, [RustTextContentBlock(text="child done")])
        root_calls += 1
        if root_calls == 1:
            return model_answer(
                action,
                [
                    RustCompletionResultToolCallPart(
                        id="program",
                        name="run_typescript",
                        arguments_json=json.dumps({
                            "code": spawn_only("worker", "private prompt")
                        }),
                    )
                ],
                finish_reason="tool_call",
            )
        return model_answer(action, [RustTextContentBlock(text="root done")])

    monkeypatch.setattr(_local_actions, "execute_completion", model)
    async with api_adapter(
        tmp_path,
        options=SessionOptions(cwd=str(tmp_path), auto_approve=True),
        process_services=process_services,
    ) as harness:
        adapter = harness.adapter
        child_id = (await _spawn_child(harness)).child_id
        await _until_turn_completed(harness)
        api = adapter._api_path
        assert api is not None
        transport = cast(Any, api.commands.transport)
        children = transport._children
        child = children.live_child(adapter.session_id, child_id)
        runtime = child._runtime_for_host()
        retained = runtime._execution_metadata
        runtime_ref = weakref.ref(runtime)
        integration = MCPRuntime(
            cache_root=tmp_path / "mcp-cache",
            cache_policy=MCPDescriptorCachePolicy(),
            authorization_provider=MagicMock(),
        )

        async def accept_snapshot(snapshot: Any, owner: Any = runtime) -> None:
            await owner.reconfigure_capability_dimension(snapshot)

        integration.bind_snapshot_acceptor(accept_snapshot)
        child._mcp_runtime = integration
        child._client_tools.own_tool_groups = _own_tool_groups(
            runtime.config.capabilities, integration, None
        )
        child._client_tools.integration_group_names = _integration_group_names(
            integration, None
        )
        assert child._client_tools.own_tool_groups is not None
        assert child._client_tools.integration_group_names is not None
        del integration, accept_snapshot, runtime
        gc.collect()
        assert runtime_ref() is not None
        before = len(telemetry_events)
        child_transport = transport._child_transports[child_id]
        publishing = asyncio.Event()
        drain = asyncio.Event()
        publish_raw = child_transport._publish

        async def delayed_publish(raw: Any) -> None:
            publishing.set()
            await drain.wait()
            await publish_raw(raw)

        monkeypatch.setattr(child_transport, "_publish", delayed_publish)
        release.set()
        await publishing.wait()
        await child._wait_for_pending_turns()
        await children.unload_child(ChildSessionHandle(session_id=child_id))
        assert child._runtime is None
        assert child._action_adapter is None
        assert children.live_child(adapter.session_id, child_id) is None
        assert child._execution_metadata is retained
        assert (executed_model, None, None) in retained.values()
        assert (None, threshold, context) in retained.values()
        assert not any(
            e["properties"].get("session_id") == child_id
            for e in telemetry_events[before:]
        )

        replay = []
        batch_events = api._batch_events

        async def remember(streams: Any, batch: Any) -> Any:
            if batch.session_id == child_id:
                replay.append(batch.batch)
            return await batch_events(streams, batch)

        with monkeypatch.context() as patched:
            patched.setattr(api, "_batch_events", remember)
            drain.set()
            assert child_transport._pump is not None
            await child_transport._pump
            gc.collect()
            assert runtime_ref() is None
            async with forwarding(harness) as delivered:
                async with asyncio.timeout(5):
                    while (
                        not any(
                            e["event_name"] == "vibe.auto_compact_triggered"
                            and e["properties"].get("session_id") == child_id
                            for e in telemetry_events[before:]
                        )
                        or adapter._child_states[child_id].session.status.type
                        == "running"
                    ):
                        await asyncio.sleep(0.01)
                await api.flush_events()
                assert any(
                    event.child_session
                    and event.session_id == child_id
                    and event.method == "history/entryAdded"
                    for event in delivered
                )
        finished = [
            e["properties"]
            for e in telemetry_events[before:]
            if e["event_name"] == "vibe.tool_call_finished"
            and e["properties"].get("session_id") == child_id
        ]
        compacted = [
            e["properties"]
            for e in telemetry_events[before:]
            if e["event_name"] == "vibe.auto_compact_triggered"
            and e["properties"].get("session_id") == child_id
        ]
        assert len(finished) == len(compacted) == 1
        assert finished[0]["model"] == executed_model
        assert finished[0]["parent_session_id"] == adapter.session_id
        assert compacted[0]["auto_compact_threshold"] == threshold
        assert compacted[0]["nb_context_tokens_before"] == context
        assert retained == {}
        sent = list(telemetry_events[before:])
        assert replay
        for batch in replay:
            await publish(adapter, batch, session_id=child_id)
        assert telemetry_events[before:] == sent


@pytest.mark.asyncio
async def test_model_capture_failure_still_executes_the_completion_once(
    root: ApiAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    child_id = (await _spawn_child(root)).child_id
    api = root.adapter._api_path
    assert api is not None
    child = cast(Any, api.commands.transport)._children.live_child(
        root.adapter.session_id, child_id
    )
    action = next(
        d.action
        for d in child._runtime_for_host()._replayed_transition.next.directives
        if getattr(d, "action", None) is not None and d.action.type == "llm_call"
    )
    assert child.adapter_config is not None
    executor = _local_actions._LocalActionState(
        child.adapter_config,
        None,
        None,
        _local_actions.HookHandlers(),
        session_id=child_id,
    )
    capture = MagicMock(side_effect=RuntimeError("optional model capture failed"))
    executor._model_execution_sink = capture
    expected = model_answer(action, [RustTextContentBlock(text="answer")])
    completion = AsyncMock(return_value=expected)
    monkeypatch.setattr(_local_actions, "execute_completion", completion)
    assert await executor.execute(action) is expected
    capture.assert_called_once()
    completion.assert_awaited_once()
    assert completion.call_args.args[0] is action
    assert completion.call_args.args[3] is child.adapter_config


@pytest.mark.asyncio
async def test_compaction_capture_failure_cannot_prevent_committed_core_updates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    from mistralai_vibe_local_harness.vibe import _session_api_state

    release = asyncio.Event()
    root_calls = 0
    child_calls = 0
    harness: ApiAdapter

    async def model(
        action: Any, _messages: Any, _tools: Any, _config: Any, **_kwargs: Any
    ) -> Any:
        nonlocal root_calls, child_calls
        if action.turn_id is not None and action.turn_id.startswith("child-"):
            if action.purpose == "compaction":
                return model_answer(action, [RustTextContentBlock(text="summary")])
            child_calls += 1
            if child_calls == 1:
                await release.wait()
                child = _executing_child(harness, action.turn_id)
                limit = child._runtime_for_host().config.settings.context.model_facts.compaction_threshold
                reply = model_answer(
                    action,
                    [
                        RustCompletionResultToolCallPart(
                            id="fault-compaction-read",
                            name="read_file",
                            arguments_json=json.dumps({"path": "missing.txt"}),
                        )
                    ],
                    finish_reason="tool_call",
                )
                return reply.model_copy(
                    update={
                        "result": reply.result.model_copy(
                            update={
                                "usage": RustTokenUsage(
                                    input_tokens=1,
                                    output_tokens=limit + 1,
                                    total_tokens=limit + 2,
                                )
                            }
                        )
                    }
                )
            return model_answer(action, [RustTextContentBlock(text="child done")])
        root_calls += 1
        if root_calls == 1:
            return model_answer(
                action,
                [
                    RustCompletionResultToolCallPart(
                        id="program",
                        name="run_typescript",
                        arguments_json=json.dumps({
                            "code": spawn_only("worker", "Look")
                        }),
                    )
                ],
                finish_reason="tool_call",
            )
        return model_answer(action, [RustTextContentBlock(text="root done")])

    monkeypatch.setattr(_local_actions, "execute_completion", model)
    async with api_adapter(
        tmp_path,
        options=SessionOptions(cwd=str(tmp_path), auto_approve=True),
        process_services=process_services,
    ) as harness:
        child_id = (await _spawn_child(harness)).child_id
        await _until_turn_completed(harness)
        await harness.runtime_session._wait_for_pending_turns()
        api = harness.adapter._api_path
        assert api is not None
        child = cast(Any, api.commands.transport)._children.live_child(
            harness.adapter.session_id, child_id
        )
        runtime = child._runtime_for_host()
        capture = MagicMock(side_effect=RuntimeError("optional context capture failed"))
        monkeypatch.setattr(_session_api_state, "context_from_public", capture)
        emitted = AsyncMock(wraps=runtime._emit_projection_event)
        monkeypatch.setattr(runtime, "_emit_projection_event", emitted)
        before = runtime.inspection.last_input_id
        release.set()
        await child._wait_for_pending_turns()
        assert capture.call_count > 0
        assert runtime.inspection.last_input_id > before
        assert emitted.await_count > 0
        stored = runtime._store.load()
        assert stored.projection_state.model_dump(
            exclude={"snapshot_sequence"}
        ) == runtime._published.model_dump(exclude={"snapshot_sequence"})
        checkpoints = [
            entry
            for entry in runtime._published.snapshot.history.entries
            if entry.get("type") == "checkpoint"
        ]
        assert any(entry.get("kind") == "compaction" for entry in checkpoints)
        assert any(
            call.args[0].projection == runtime._published
            for call in emitted.await_args_list
        )


@pytest.mark.asyncio
async def test_child_execution_metadata_limit_is_validated_inherited_and_pinned(
    root: ApiAdapter,
) -> None:
    from mistralai_vibe_local_harness.vibe import LocalRuntimeAdapterConfig

    assert LocalRuntimeAdapterConfig().execution_metadata_limit == 1_000
    for invalid in (0, -1):
        with pytest.raises(
            ValueError, match="execution_metadata_limit must be positive"
        ):
            LocalRuntimeAdapterConfig(execution_metadata_limit=invalid)
    session = root.runtime_session
    assert session.adapter_config is not None
    configured = replace(session.adapter_config, execution_metadata_limit=2)
    assert (
        configured.forked_with(
            workspace=configured.workspace, ports=configured.fork_ports()
        ).execution_metadata_limit
        == 2
    )
    session.apply_adapter_config(configured)
    await session.reconfigure_subagents(configured)
    child_id = (await _spawn_child(root)).child_id
    api = root.adapter._api_path
    assert api is not None
    child = cast(Any, api.commands.transport)._children.live_child(
        root.adapter.session_id, child_id
    )
    runtime = child._runtime_for_host()
    assert (
        child.adapter_config is not None
        and child.adapter_config.execution_metadata_limit == 2
    )
    assert runtime._execution_metadata_limit == 2
    child.apply_adapter_config(
        replace(child.adapter_config, execution_metadata_limit=5)
    )
    assert runtime._execution_metadata_limit == 2
    runtime._retain_execution_metadata("first", ("first-model", 11, 12))
    runtime._retain_execution_metadata("second", ("second-model", None, None))
    runtime._retain_execution_metadata("second", ("changed-model", 99, 100))
    assert runtime._execution_metadata["second"] == ("second-model", None, None)
    runtime._retain_execution_metadata("third", (None, 21, 22))
    assert list(runtime._execution_metadata.items()) == [
        ("second", ("second-model", None, None)),
        ("third", (None, 21, 22)),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["lookup", "emitter"])
async def test_child_mid_batch_telemetry_fault_preserves_other_effects_and_delivery(
    root: ApiAdapter,
    monkeypatch: pytest.MonkeyPatch,
    telemetry_events: list[dict[str, Any]],
    fault: str,
) -> None:
    from vibe.app_server.events import HistoryEntryAdded, SessionUpdated

    adapter = root.adapter
    child_id = (await _spawn_child(root)).child_id
    api = adapter._api_path
    assert api is not None
    session = api._states[child_id]._session
    assert session is not None
    call_a, result_a = _bash_call("batch-a", "private command A", "private output A")
    call_b, result_b = _bash_call("batch-b", "private command B", "private output B")
    entries = [
        entry.model_copy(update={"index": 30 + index, "turn_id": "batch-turn"})
        for index, entry in enumerate((call_a, result_a, call_b, result_b))
    ]
    checkpoint = CheckpointHistoryEntry(
        id="batch-compaction-c",
        index=34,
        turn_id="batch-turn",
        generation_status="complete",
        created_at=1,
        updated_at=2,
        checkpoint_kind="compaction",
        message="private summary C",
        details={"trigger": "automatic"},
    )
    _execution_metadata(adapter, child_id, call_a.id, model="captured-model-A")
    _execution_metadata(adapter, child_id, call_b.id, model="captured-model-B")
    _execution_metadata(
        adapter, child_id, checkpoint.id, model=None, threshold=8765, context=4321
    )
    batch = StreamBatches(child_id).batch(
        *(HistoryEntryAddedEvent(entry=entry) for entry in entries),
        HistoryEntryCompletedEvent(entry=checkpoint),
        SessionUpdatedEvent(
            session=session.model_copy(update={"title": "batch delivered"})
        ),
    )
    fail_b = True
    take = api.commands.transport._take_execution_metadata
    service_type = type(adapter._session_telemetry)
    emit = service_type.record_tool_call_finished

    def lookup(target: str, effect_id: str) -> Any:
        if fail_b and fault == "lookup" and effect_id == "effect-batch-b":
            raise RuntimeError("optional middle lookup failed")
        return take(target, effect_id)

    def emitter(service: Any, **properties: Any) -> None:
        if fail_b and fault == "emitter" and properties["model"] == "captured-model-B":
            raise RuntimeError("optional middle emitter failed")
        emit(service, **properties)

    lookups = MagicMock(side_effect=lookup)
    emits = MagicMock(side_effect=emitter)
    with monkeypatch.context() as patched:
        patched.setattr(api.commands.transport, "_take_execution_metadata", lookups)
        patched.setattr(
            service_type,
            "record_tool_call_finished",
            lambda service, **properties: emits(service, **properties),
        )
        before = len(telemetry_events)
        delivered = await publish(adapter, batch, session_id=child_id)
        sent = telemetry_events[before:]
        assert [event["event_name"] for event in sent] == [
            "vibe.tool_call_finished",
            "vibe.auto_compact_triggered",
        ]
        assert sent[0]["properties"]["model"] == "captured-model-A"
        assert sent[1]["properties"]["auto_compact_threshold"] == 8765
        assert sent[1]["properties"]["nb_context_tokens_before"] == 4321
        assert sent[1]["properties"]["status"] == "success"
        assert all(
            event["properties"]["session_id"] == child_id
            and event["properties"]["parent_session_id"] == adapter.session_id
            for event in sent
        )
        expected_ids = {"effect-batch-a", "effect-batch-b", checkpoint.id}
        assert expected_ids <= api._child_telemetry[child_id].recorded
        assert {
            event.event.entry.id
            for event in delivered
            if isinstance(event.event, HistoryEntryAdded)
            and event.session_id == child_id
        } == expected_ids
        assert any(
            isinstance(event.event, SessionUpdated)
            and event.session_id == child_id
            and event.event.session.title == "batch delivered"
            for event in delivered
        )
        assert expected_ids <= {
            entry.id for entry in adapter._child_states[child_id].history or []
        }
        assert adapter._child_states[child_id].session.title == "batch delivered"
        assert [call.args[1] for call in lookups.call_args_list] == [
            "effect-batch-a",
            "effect-batch-b",
            checkpoint.id,
        ]
        lookup_count, emit_count = lookups.call_count, emits.call_count
        fail_b = False
        await publish(adapter, batch, session_id=child_id)
        assert telemetry_events[before:] == sent
        assert lookups.call_count == lookup_count
        assert emits.call_count == emit_count


def _record_artifacts(
    adapter: Any, monkeypatch: pytest.MonkeyPatch
) -> FakeSessionBackendServices:
    from vibe.app_server import _pull_request_cache as cache_module

    def fail(*_args: object, **_kwargs: object) -> None:
        raise ForgeSyncError("no provider read in tests")

    monkeypatch.setattr(cache_module, "find_cli_binary", lambda name: name)
    monkeypatch.setattr(cache_module, "read_github_checks", fail)
    monkeypatch.setattr(cache_module, "read_github_pull_requests", fail)
    services = FakeSessionBackendServices()
    adapter._services = services
    return services


def _created_artifacts(
    services: FakeSessionBackendServices,
) -> list[ArtifactCreatedParams]:
    return [
        cast(ArtifactCreatedParams, params)
        for method, params in services.notifications
        if method == "artifacts/created"
    ]


def _pr_creation(call_id: str, number: int) -> list[Any]:
    return _bash_call(
        call_id,
        "gh pr create --fill",
        f"https://github.com/mistralai/vibe/pull/{number}\n",
        returncode=0,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("subscribed", [True, False])
async def test_a_pr_a_subagent_creates_is_attached_to_the_root(
    root: ApiAdapter, monkeypatch: pytest.MonkeyPatch, subscribed: bool
) -> None:
    adapter = root.adapter
    api = adapter._api_path
    assert api is not None
    child_id = (await _spawn_child(root)).child_id
    if not subscribed:
        await _until_turn_completed(root)
        await cast(Any, root.events).aclose()
    assert api._has_client_consumers() is subscribed
    services = _record_artifacts(adapter, monkeypatch)
    call, result = _pr_creation("child-pr", 7)

    await _publish_child(
        adapter,
        child_id,
        HistoryEntryAddedEvent(entry=call),
        HistoryEntryAddedEvent(entry=result),
    )
    await _publish_child(adapter, child_id, HistoryEntryCompletedEvent(entry=result))

    artifacts = adapter._artifact_service.list_artifacts()
    assert [a.external_key for a in artifacts] == ["github.com/mistralai/vibe/pull/7"]
    assert [a.session_id for a in artifacts] == [adapter.session_id]
    created = _created_artifacts(services)
    assert [params.session_id for params in created] == [adapter.session_id]
    assert (
        created[0].artifact.external_url == "https://github.com/mistralai/vibe/pull/7"
    )


def _reopen_after(adapter: Any, child_id: str) -> None:
    adapter._shell_seeded_children.clear()
    adapter._process_seeded_children.clear()
    adapter._opened_at_ms = adapter._child_states[child_id].session.created_at + 1


async def _adopt_with(api: Any, child_id: str, *entries: Any) -> None:
    read, extensions = await api._read(child_id, 100)
    assert read.state.history is not None
    history = read.state.history.model_copy(
        update={"items": [*read.state.history.items, *entries]}
    )
    read = read.model_copy(
        update={"state": read.state.model_copy(update={"history": history})}
    )
    await api._adopt_child(child_id, read, extensions)


@pytest.mark.asyncio
async def test_an_adopted_subagent_history_is_not_detected_again_but_the_root_is(
    root: ApiAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = root.adapter
    api = adapter._api_path
    assert api is not None
    child_id = (await _spawn_child(root)).child_id
    services = _record_artifacts(adapter, monkeypatch)
    call, result = _pr_creation("shared-pr", 8)
    # A fresh process adopts the subagent with its history for the first time.
    _reopen_after(adapter, child_id)

    await _adopt_with(api, child_id, call, result)
    await _publish_child(
        adapter,
        child_id,
        HistoryEntryCompletedEvent(entry=result.model_copy(update={"updated_at": 3})),
    )

    assert adapter._artifact_service.list_artifacts() == []
    assert _created_artifacts(services) == []

    await publish(
        adapter,
        StreamBatches(adapter.session_id).batch(
            HistoryEntryAddedEvent(entry=call), HistoryEntryAddedEvent(entry=result)
        ),
    )

    assert [a.external_key for a in adapter._artifact_service.list_artifacts()] == [
        "github.com/mistralai/vibe/pull/8"
    ]
    assert [params.session_id for params in _created_artifacts(services)] == [
        adapter.session_id
    ]
    assert {
        (adapter.session_id, "effect-shared-pr"),
        (child_id, "effect-shared-pr"),
    } <= adapter._processed_effect_ids


@pytest.mark.asyncio
async def test_a_pr_a_new_subagent_made_before_its_first_read_is_detected(
    root: ApiAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = root.adapter
    api = adapter._api_path
    assert api is not None
    child_id = (await _spawn_child(root)).child_id
    services = _record_artifacts(adapter, monkeypatch)
    call, result = _pr_creation("fast-pr", 12)
    adapter._shell_seeded_children.clear()

    await _adopt_with(api, child_id, call, result)
    await _publish_child(
        adapter,
        child_id,
        HistoryEntryCompletedEvent(entry=result.model_copy(update={"updated_at": 3})),
    )

    assert [a.external_key for a in adapter._artifact_service.list_artifacts()] == [
        "github.com/mistralai/vibe/pull/12"
    ]
    assert [params.session_id for params in _created_artifacts(services)] == [
        adapter.session_id
    ]


@pytest.mark.asyncio
async def test_a_subagent_first_read_without_history_does_not_detect_its_past(
    root: ApiAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = root.adapter
    api = adapter._api_path
    assert api is not None
    child_id = (await _spawn_child(root)).child_id
    services = _record_artifacts(adapter, monkeypatch)
    call, result = _pr_creation("old-pr", 11)
    _reopen_after(adapter, child_id)
    read, extensions = await api._read(child_id, 100)
    without_history = read.model_copy(
        update={"state": read.state.model_copy(update={"history": None})}
    )

    await api._adopt_child(child_id, without_history, extensions)
    await _adopt_with(api, child_id, call, result)
    await _publish_child(
        adapter,
        child_id,
        HistoryEntryCompletedEvent(entry=result.model_copy(update={"updated_at": 3})),
    )

    assert adapter._artifact_service.list_artifacts() == []
    assert _created_artifacts(services) == []


@pytest.mark.asyncio
async def test_a_subagent_pr_made_while_the_stream_was_down_is_detected_on_the_re_read(
    root: ApiAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = root.adapter
    api = adapter._api_path
    assert api is not None
    child_id = (await _spawn_child(root)).child_id
    services = _record_artifacts(adapter, monkeypatch)
    call, result = _pr_creation("gap-pr", 10)

    await _adopt_with(api, child_id, call, result)
    await _publish_child(
        adapter,
        child_id,
        HistoryEntryCompletedEvent(entry=result.model_copy(update={"updated_at": 3})),
    )
    await _adopt_with(api, child_id, call, result)
    await _publish_child(
        adapter,
        child_id,
        HistoryEntryCompletedEvent(entry=result.model_copy(update={"updated_at": 4})),
    )

    assert [a.external_key for a in adapter._artifact_service.list_artifacts()] == [
        "github.com/mistralai/vibe/pull/10"
    ]
    assert [params.session_id for params in _created_artifacts(services)] == [
        adapter.session_id
    ]


@pytest.mark.asyncio
async def test_subagent_prs_are_not_collected_with_pr_monitoring_off(
    root: ApiAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = root.adapter
    child_id = (await _spawn_child(root)).child_id
    services = _record_artifacts(adapter, monkeypatch)
    await adapter._context.config_orchestrator.set_field(
        "/enable_pr_monitoring", False, target_layer="overrides"
    )
    call, result = _pr_creation("child-pr", 9)

    await _publish_child(
        adapter,
        child_id,
        HistoryEntryAddedEvent(entry=call),
        HistoryEntryAddedEvent(entry=result),
    )

    assert adapter._pending_shell_effects == []
    assert not any(key[0] == child_id for key in adapter._processed_effect_ids)
    assert adapter._artifact_service.list_artifacts() == []
    assert _created_artifacts(services) == []


def _finished_pr_process(process_id: str) -> BackgroundProcessesUpdatedEvent:
    return BackgroundProcessesUpdatedEvent(
        processes=[
            BackgroundProcess(
                process_id=process_id,
                command="gh pr create --fill",
                status="completed",
                exit_code=0,
                started_at=1,
            )
        ]
    )


def _read_pr_output(
    adapter: Any, monkeypatch: pytest.MonkeyPatch, number: int
) -> AsyncMock:
    data = f"https://github.com/mistralai/vibe/pull/{number}\n".encode()
    read = AsyncMock(
        return_value=BackgroundProcessOutputAvailable(
            process_id="p-1",
            output_base64=base64.b64encode(data).decode(),
            output_start_cursor=0,
            next_cursor=len(data),
            bytes_available=len(data),
            has_more=False,
            truncated_before=False,
            is_final=True,
        )
    )
    monkeypatch.setattr(adapter._commands, "read_background_process_output", read)
    return read


@pytest.mark.asyncio
@pytest.mark.parametrize("subscribed", [True, False])
@pytest.mark.parametrize("started_by", ["root", "subagent"])
async def test_a_pr_a_background_command_creates_is_attached_to_the_root(
    root: ApiAdapter, monkeypatch: pytest.MonkeyPatch, subscribed: bool, started_by: str
) -> None:
    adapter = root.adapter
    api = adapter._api_path
    assert api is not None
    child_id = (await _spawn_child(root)).child_id
    if not subscribed:
        await _until_turn_completed(root)
        await cast(Any, root.events).aclose()
    assert api._has_client_consumers() is subscribed
    services = _record_artifacts(adapter, monkeypatch)
    read = _read_pr_output(adapter, monkeypatch, 12)
    session_id = adapter.session_id if started_by == "root" else child_id

    for _ in range(2):
        await publish(
            adapter,
            StreamBatches(session_id).batch(_finished_pr_process("p-1")),
            session_id=session_id,
        )

    artifacts = adapter._artifact_service.list_artifacts()
    assert [a.external_key for a in artifacts] == ["github.com/mistralai/vibe/pull/12"]
    assert [params.session_id for params in _created_artifacts(services)] == [
        adapter.session_id
    ]
    assert [call.args[0] for call in read.await_args_list] == [session_id]
    assert (session_id, "process:p-1") in adapter._processed_effect_ids


@pytest.mark.asyncio
async def test_a_subagent_followed_without_history_does_not_detect_its_past_processes(
    root: ApiAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = root.adapter
    api = adapter._api_path
    assert api is not None
    child_id = (await _spawn_child(root)).child_id
    services = _record_artifacts(adapter, monkeypatch)
    read_output = _read_pr_output(adapter, monkeypatch, 13)
    finished = _finished_pr_process("old-p")
    _reopen_after(adapter, child_id)
    read, extensions = await api._read(child_id, 100)
    without_history = read.model_copy(
        update={
            "state": read.state.model_copy(
                update={"history": None, "background_processes": finished.processes}
            )
        }
    )

    await api._adopt_child(child_id, without_history, extensions)
    await _publish_child(adapter, child_id, finished)

    read_output.assert_not_awaited()
    assert adapter._artifact_service.list_artifacts() == []
    assert _created_artifacts(services) == []


@pytest.mark.asyncio
async def test_a_subagent_pr_process_that_ended_while_the_stream_was_down_is_detected_on_the_re_read(
    root: ApiAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = root.adapter
    api = adapter._api_path
    assert api is not None
    child_id = (await _spawn_child(root)).child_id
    services = _record_artifacts(adapter, monkeypatch)
    _read_pr_output(adapter, monkeypatch, 14)
    assert child_id in adapter._process_seeded_children
    read, extensions = await api._read(child_id, 100)
    reread = read.model_copy(
        update={
            "state": read.state.model_copy(
                update={"background_processes": _finished_pr_process("gap-p").processes}
            )
        }
    )

    await api._adopt_child(child_id, reread, extensions)
    await adapter._drain_pending_shell_effects()

    assert [a.external_key for a in adapter._artifact_service.list_artifacts()] == [
        "github.com/mistralai/vibe/pull/14"
    ]
    assert [params.session_id for params in _created_artifacts(services)] == [
        adapter.session_id
    ]


@pytest.mark.asyncio
async def test_a_new_subagents_pr_process_that_ended_before_its_first_read_is_detected(
    root: ApiAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = root.adapter
    api = adapter._api_path
    assert api is not None
    child_id = (await _spawn_child(root)).child_id
    services = _record_artifacts(adapter, monkeypatch)
    _read_pr_output(adapter, monkeypatch, 15)
    adapter._process_seeded_children.clear()
    read, extensions = await api._read(child_id, 100)
    first = read.model_copy(
        update={
            "state": read.state.model_copy(
                update={
                    "history": None,
                    "background_processes": _finished_pr_process("fast-p").processes,
                }
            )
        }
    )

    await api._adopt_child(child_id, first, extensions)
    await adapter._drain_pending_shell_effects()

    assert [a.external_key for a in adapter._artifact_service.list_artifacts()] == [
        "github.com/mistralai/vibe/pull/15"
    ]
    assert [params.session_id for params in _created_artifacts(services)] == [
        adapter.session_id
    ]


@pytest.mark.asyncio
async def test_waking_a_subagent_records_the_pr_process_its_adoption_queued(
    root: ApiAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = root.adapter
    api = adapter._api_path
    assert api is not None
    await _spawn_child(root)
    services = _record_artifacts(adapter, monkeypatch)
    _read_pr_output(adapter, monkeypatch, 16)

    async def adopt(_streams: Any, child_id: str) -> list[Any]:
        adapter._collect_process_effects(
            child_id,
            [
                PublicBackgroundProcess(
                    process_id="woken-p",
                    command="gh pr create --fill",
                    status="completed",
                    exit_code=0,
                    created_at="2026-10-13T10:05:00Z",
                )
            ],
        )
        return []

    monkeypatch.setattr(api, "_adopt_registered_subagent", adopt)
    assert api._streams is not None and api._streams.follow_children

    await api.wake_child("idle-child")

    assert [a.external_key for a in adapter._artifact_service.list_artifacts()] == [
        "github.com/mistralai/vibe/pull/16"
    ]
    assert [params.session_id for params in _created_artifacts(services)] == [
        adapter.session_id
    ]


@pytest.mark.asyncio
async def test_recovering_a_subagent_records_the_pr_process_its_commit_queued(
    root: ApiAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = root.adapter
    api = adapter._api_path
    assert api is not None
    streams = api._streams
    assert streams is not None
    services = _record_artifacts(adapter, monkeypatch)
    _read_pr_output(adapter, monkeypatch, 17)
    sentinel = object()

    def commit(_streams: Any, child_id: str, _read: Any, _state: Any) -> list[Any]:
        adapter._collect_process_effects(
            child_id,
            [
                PublicBackgroundProcess(
                    process_id="recovered-p",
                    command="gh pr create --fill",
                    status="completed",
                    exit_code=0,
                    created_at="2026-10-13T10:05:00Z",
                )
            ],
        )
        return []

    monkeypatch.setattr(
        streams, "active_subagents", AsyncMock(return_value=["recovered-child"])
    )
    monkeypatch.setattr(
        api, "_prepare_adopted_child", AsyncMock(return_value=(sentinel, sentinel))
    )
    monkeypatch.setattr(api, "_commit_adopted_child_locked", commit)

    assert await api._recover_children_once(streams) == "ok"

    assert [a.external_key for a in adapter._artifact_service.list_artifacts()] == [
        "github.com/mistralai/vibe/pull/17"
    ]
    assert [params.session_id for params in _created_artifacts(services)] == [
        adapter.session_id
    ]
