from __future__ import annotations

from typing import Any

from pydantic import JsonValue, ValidationError
import pytest

from vibe.app_server._effect_output_cap import (
    EFFECT_OUTPUT_TEXT_MAX_CHARS,
    TRUNCATION_MARKER,
)
from vibe.app_server._patch import apply_json_patch, make_json_patch
from vibe.app_server._projector import EventProjector
from vibe.app_server.events import (
    ChildSessionUpdated,
    ClientProjection,
    EntryDumps,
    EventSequenceError,
    HistoryEntryAdded,
    HistoryEntryUpdated,
    MCPAuthorizationRequiredEvent,
    ServerError,
    ServerWarning,
    SessionCompacted,
    SessionSnapshot,
    StatsUpdated,
    TurnQueueUpdated,
    UnknownNotificationError,
    parse_server_event,
    reconcile_snapshot,
    unchanged_prefix,
)
from vibe.app_server.models import (
    ApprovalCallbackDetail,
    CompletedEffectState,
    EffectCallDisplay,
    EffectResultDisplay,
    IdleSessionStatus,
    OpenCallbackState,
    PublicCallbackEntry,
    PublicChildSession,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    PublicError,
    PublicHistoryEntry,
    PublicMessageEntry,
    PublicQueuedTurn,
    PublicRetryCategory,
    PublicRetryState,
    PublicSession,
    PublicSessionState,
    PublicTurn,
    PublicTurnQueue,
    PublicTurnStatus,
    ResourceContentBlock,
    RunningEffectState,
    RunningSessionStatus,
    TextContentBlock,
    TokenUsage,
)
from vibe.app_server.protocol import (
    ChildSessionUpdatedParams,
    JsonPatchOperation,
    MCPAuthRequiredParams,
    Notification,
    SessionTextContentBlock,
    TurnCompletedParams,
    TurnQueueUpdatedParams,
    TurnUserInputEntry,
)
from vibe.core.tools.builtins.read_file import ReadFile, ReadFileArgs
from vibe.core.types import (
    AssistantEvent,
    BaseEvent,
    ImageAttachment,
    InlineImageSource,
    SessionTitleUpdatedEvent,
    ToolCallEvent,
    ToolStreamEvent,
    UserMessageEvent,
)
from vibe.user_content import UserDisplayContent, UserResourceLink
from vibe.utils.tool_presentation import ToolCallPresentation, ToolEffectKind


def _projection() -> ClientProjection:
    return ClientProjection(
        PublicSessionState(
            event_id=0,
            session=PublicSession(
                id="session-1", status=IdleSessionStatus(), created_at=1, updated_at=1
            ),
            history=[],
            turns=[],
            active_callbacks=[],
        )
    )


def _notification(sequence: int, update) -> Notification:
    params = update.params.model_copy(update={"event_id": sequence})
    return Notification(
        method=update.method, params=params.model_dump(mode="json", by_alias=True)
    )


def _queued_turn(item_id: str, message_id: str, text: str) -> PublicQueuedTurn:
    return PublicQueuedTurn(
        id=item_id,
        created_at=1,
        entries=[
            TurnUserInputEntry(
                entry_id=message_id, content=[SessionTextContentBlock(text=text)]
            )
        ],
    )


@pytest.mark.parametrize(
    ("method", "params", "event_type"),
    [
        (
            "warning",
            {"warning": {"message": "non-fatal", "code": "warning"}},
            ServerWarning,
        ),
        (
            "error",
            {"error": {"message": "background failed", "code": "runtime"}},
            ServerError,
        ),
    ],
)
def test_server_warning_and_error_notifications_are_typed(
    method: str,
    params: dict[str, JsonValue],
    event_type: type[ServerWarning | ServerError],
) -> None:
    event = parse_server_event(Notification(method=method, params=params))

    assert event is not None
    assert isinstance(event, event_type)
    if isinstance(event, ServerWarning):
        error = event.params.warning
    else:
        error = event.params.error
    assert isinstance(error, PublicError)


def test_mcp_authorization_required_notification_is_typed() -> None:
    params = MCPAuthRequiredParams(
        session_id="session-1",
        name="oauth",
        descriptor_revision="revision-2",
        observed_connection_revision="connection-1",
    )

    event = parse_server_event(
        Notification(
            method="mcp_catalog/authRequired",
            params=params.model_dump(mode="json", by_alias=True),
        )
    )

    assert event == MCPAuthorizationRequiredEvent(params)


def test_child_session_update_notification_is_typed() -> None:
    child = PublicChildSession(
        id="child-1",
        name="test-audit",
        agent_type="explore",
        status=RunningSessionStatus(active_turn_id="turn-child-1"),
        created_at=1,
        updated_at=2,
        token_usage=TokenUsage(input_tokens=800, output_tokens=200, total_tokens=1_000),
    )
    params = ChildSessionUpdatedParams(
        event_id=1, session_id="session-1", emitted_at=3, child_session=child
    )
    notification = Notification(
        method="session/childSessionUpdated",
        params=params.model_dump(mode="json", by_alias=True),
    )

    projection = _projection()
    event = projection.consume(notification)

    assert event == ChildSessionUpdated(child)
    assert projection.state.child_sessions == [child]
    assert projection.last_event_id == 1


def test_child_session_update_participates_in_root_event_sequence() -> None:
    projection = _projection()
    child = PublicChildSession(
        id="child-1",
        name="test-audit",
        agent_type="explore",
        status=IdleSessionStatus(),
        created_at=1,
        updated_at=1,
    )
    params = ChildSessionUpdatedParams(
        event_id=1, session_id="session-1", emitted_at=3, child_session=child
    )
    projection.consume(
        Notification(
            method="session/childSessionUpdated",
            params=params.model_dump(mode="json", by_alias=True),
        )
    )
    with pytest.raises(EventSequenceError, match="expected 2, received 3"):
        projection.consume(
            Notification(
                method="session/childSessionUpdated",
                params=params.model_copy(update={"event_id": 3}).model_dump(
                    mode="json", by_alias=True
                ),
            )
        )


def test_snapshot_reconciliation_replays_child_session_summaries() -> None:
    previous = _projection().state
    child = PublicChildSession(
        id="child-1",
        name="test-audit",
        agent_type="explore",
        status=IdleSessionStatus(),
        created_at=1,
        updated_at=1,
    )
    current = previous.model_copy(update={"child_sessions": [child]}, deep=True)

    events = reconcile_snapshot(previous, current)

    assert ChildSessionUpdated(child) in events


class PrivateRuntimeEvent(BaseEvent):
    secret: str


def test_snapshot_reconciliation_replays_missing_stream_updates() -> None:
    entry = PublicMessageEntry(
        id="assistant-1",
        session_id="session-1",
        turn_id="turn-1",
        role="assistant",
        content=[TextContentBlock(text="hell")],
        generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
        created_at=1,
        updated_at=1,
    )
    previous = _projection().state.model_copy(update={"history": [entry]}, deep=True)
    completed = entry.model_copy(
        update={
            "content": [TextContentBlock(text="hello")],
            "generation_status": PublicEntryGenerationStatus.COMPLETED,
            "updated_at": 2,
        }
    )
    current = previous.model_copy(
        update={"history": [completed], "event_id": 4}, deep=True
    )

    events = reconcile_snapshot(previous, current)

    assert isinstance(events[0], SessionSnapshot)
    update = next(event for event in events if isinstance(event, HistoryEntryUpdated))
    assert any(
        operation.op == "append"
        and operation.path == "/content/0/text"
        and operation.value == "o"
        for operation in update.patch
    )
    assert apply_json_patch(
        entry.model_dump(mode="json", by_alias=True), update.patch
    ) == completed.model_dump(mode="json", by_alias=True)


def _streaming_entry(
    text: str,
    updated_at: int = 1,
    status: PublicEntryGenerationStatus = PublicEntryGenerationStatus.IN_PROGRESS,
) -> PublicMessageEntry:
    return PublicMessageEntry(
        id="assistant-1",
        session_id="session-1",
        turn_id="turn-1",
        role="assistant",
        content=[TextContentBlock(text=text)],
        generation_status=status,
        created_at=1,
        updated_at=updated_at,
    )


def _entry_patch(
    previous: PublicMessageEntry, current: PublicMessageEntry, entry_dumps: EntryDumps
) -> list[JsonPatchOperation]:
    base = _projection().state
    return next(
        event.patch
        for event in reconcile_snapshot(
            base.model_copy(update={"history": [previous]}),
            base.model_copy(update={"history": [current]}),
            entry_dumps=entry_dumps,
        )
        if isinstance(event, HistoryEntryUpdated)
    )


def _fresh_patch(
    previous: PublicMessageEntry, current: PublicMessageEntry
) -> list[JsonPatchOperation]:
    return make_json_patch(
        previous.model_dump(mode="json", by_alias=True),
        current.model_dump(mode="json", by_alias=True),
        append_paths={"/content/0/text"},
    )


def test_reconciling_a_streaming_entry_dumps_each_version_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tokens = ["Stream", "ing", ",", " tok", "ens", "!"]
    versions = [
        _streaming_entry("".join(tokens[: index + 1]), updated_at=index + 1)
        for index in range(len(tokens))
    ]
    expected = [
        _fresh_patch(previous, current)
        for previous, current in zip(versions, versions[1:], strict=False)
    ]
    dumped: list[int] = []
    model_dump = PublicMessageEntry.model_dump

    def counting_dump(self: PublicMessageEntry, **kwargs: Any) -> dict[str, Any]:
        dumped.append(self.updated_at)
        return model_dump(self, **kwargs)

    monkeypatch.setattr(PublicMessageEntry, "model_dump", counting_dump)
    entry_dumps: EntryDumps = {}

    patches = [
        _entry_patch(previous, current, entry_dumps)
        for previous, current in zip(versions, versions[1:], strict=False)
    ]

    assert dumped == [entry.updated_at for entry in versions]
    assert patches == expected
    assert sorted(patches[0], key=lambda operation: operation.path) == [
        JsonPatchOperation(op="append", path="/content/0/text", value="ing"),
        JsonPatchOperation(op="replace", path="/updatedAt", value=2),
    ]


def test_entry_dumps_keep_only_the_latest_in_progress_version() -> None:
    first = _streaming_entry("stream")
    second = _streaming_entry("streaming", updated_at=2)
    completed = _streaming_entry(
        "streaming!", updated_at=3, status=PublicEntryGenerationStatus.COMPLETED
    )
    entry_dumps: EntryDumps = {}

    _entry_patch(first, second, entry_dumps)
    assert [entry for entry, _ in entry_dumps.values()] == [second]

    _entry_patch(second, completed, entry_dumps)
    assert entry_dumps == {}


def test_entry_dumps_forget_an_entry_a_resync_dropped() -> None:
    first = _streaming_entry("stream")
    second = _streaming_entry("streaming", updated_at=2)
    entry_dumps: EntryDumps = {}
    _entry_patch(first, second, entry_dumps)
    base = _projection().state

    reconcile_snapshot(
        base.model_copy(update={"history": [second]}),
        base.model_copy(update={"history": []}),
        entry_dumps=entry_dumps,
    )

    assert entry_dumps == {}


def test_entry_dumps_keep_an_unchanged_entry_still_in_history() -> None:
    first = _streaming_entry("stream")
    second = _streaming_entry("streaming", updated_at=2)
    added = _streaming_entry("other").model_copy(update={"id": "assistant-2"})
    entry_dumps: EntryDumps = {}
    _entry_patch(first, second, entry_dumps)
    base = _projection().state

    reconcile_snapshot(
        base.model_copy(update={"history": [second]}),
        base.model_copy(update={"history": [second, added]}),
        entry_dumps=entry_dumps,
    )

    assert [entry for entry, _ in entry_dumps.values()] == [second]


def test_entry_dumps_ignore_a_version_replaced_outside_reconciliation() -> None:
    first = _streaming_entry("stream")
    second = _streaming_entry("streaming", updated_at=2)
    replaced = _streaming_entry("streaming, replaced", updated_at=3)
    after = _streaming_entry("streaming, replaced!", updated_at=4)
    entry_dumps: EntryDumps = {}
    _entry_patch(first, second, entry_dumps)

    assert _entry_patch(replaced, after, entry_dumps) == _fresh_patch(replaced, after)


def test_reconciling_mutated_completed_entry_emits_patch_without_retaining_dumps() -> (
    None
):
    completed = _streaming_entry(
        "settled", updated_at=1, status=PublicEntryGenerationStatus.COMPLETED
    )
    mutated = _streaming_entry(
        "settled (annotated)",
        updated_at=2,
        status=PublicEntryGenerationStatus.COMPLETED,
    )
    entry_dumps: EntryDumps = {}

    assert _entry_patch(completed, mutated, entry_dumps) == _fresh_patch(
        completed, mutated
    )
    assert entry_dumps == {}


def test_reconciling_states_that_share_a_prefix_emits_only_what_follows() -> None:
    """*Prepare*: Two states that share their first entry object; after it, the
        current state changes the second entry, adds a third, and drops nothing.
    *Do*: Reconcile them, and measure their shared prefix.
    *Assert*: The shared prefix ends at the changed entry, and only the change
        and the addition become events, as a full comparison gives.
    """

    # Prepare
    def message(entry_id: str, text: str) -> PublicMessageEntry:
        return PublicMessageEntry(
            id=entry_id,
            session_id="session-1",
            turn_id="turn-1",
            role="assistant",
            content=[TextContentBlock(text=text)],
            generation_status=PublicEntryGenerationStatus.COMPLETED,
            created_at=1,
            updated_at=1,
        )

    shared = message("assistant-1", "kept")
    previous = _projection().state.model_copy(
        update={"history": [shared, message("assistant-2", "old")]}
    )
    current = previous.model_copy(
        update={
            "history": [
                shared,
                message("assistant-2", "new"),
                message("assistant-3", "added"),
            ]
        }
    )

    # Do
    events = reconcile_snapshot(previous, current)

    # Assert
    assert unchanged_prefix(previous.history or [], current.history or []) == 1
    assert [
        (type(event).__name__, event.entry.id)
        for event in events
        if isinstance(event, HistoryEntryAdded | HistoryEntryUpdated)
    ] == [("HistoryEntryUpdated", "assistant-2"), ("HistoryEntryAdded", "assistant-3")]


def test_reconnect_replays_steered_user_before_later_output_and_queue_update() -> None:
    queued = _queued_turn("queue-1", "message-1", "steer me")
    previous = _projection().state.model_copy(
        update={"turn_queue": PublicTurnQueue(items=[queued])}, deep=True
    )
    steered = PublicMessageEntry(
        id="message-1",
        session_id="session-1",
        turn_id="turn-1",
        role="user",
        content=[TextContentBlock(text="steer me")],
        source="turn_steer",
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        created_at=2,
        updated_at=2,
    )
    later = PublicMessageEntry(
        id="assistant-1",
        session_id="session-1",
        turn_id="turn-1",
        role="assistant",
        content=[TextContentBlock(text="after steer")],
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        created_at=3,
        updated_at=3,
    )
    current = previous.model_copy(
        update={
            "event_id": 4,
            "history": [steered, later],
            "turn_queue": PublicTurnQueue(),
        },
        deep=True,
    )

    events = reconcile_snapshot(previous, current)

    assert [type(event) for event in events] == [
        SessionSnapshot,
        HistoryEntryAdded,
        HistoryEntryAdded,
        TurnQueueUpdated,
    ]
    added = [event.entry for event in events if isinstance(event, HistoryEntryAdded)]
    assert [entry.id for entry in added] == ["message-1", "assistant-1"]
    assert isinstance(added[0], PublicMessageEntry)
    assert added[0].source == "turn_steer"


def test_turn_queue_update_replaces_public_queue_state() -> None:
    projection = _projection()
    queue = PublicTurnQueue(
        items=[_queued_turn("queue-1", "message-1", "next")], paused=True
    )
    notification = Notification(
        method="turn/queueUpdated",
        params=TurnQueueUpdatedParams(
            event_id=1, session_id="session-1", queue=queue, emitted_at=2
        ).model_dump(mode="json", by_alias=True),
    )

    event = projection.consume(notification)

    assert isinstance(event, TurnQueueUpdated)
    assert event.queue == queue
    assert projection.state.turn_queue == queue


def test_turn_queue_read_does_not_overwrite_newer_notification() -> None:
    projection = _projection()
    response_queue = PublicTurnQueue(
        items=[_queued_turn("queue-1", "message-1", "next")]
    )
    after_event_id = projection.last_event_id
    notification = Notification(
        method="turn/queueUpdated",
        params=TurnQueueUpdatedParams(
            event_id=1, session_id="session-1", queue=PublicTurnQueue(), emitted_at=2
        ).model_dump(mode="json", by_alias=True),
    )

    projection.consume(notification)
    queue = projection.adopt_turn_queue(response_queue, after_event_id=after_event_id)

    assert queue == PublicTurnQueue()
    assert projection.state.turn_queue == PublicTurnQueue()


def test_enqueue_reconciliation_only_skips_a_retired_queue_item() -> None:
    projection = _projection()
    existing = _queued_turn("queue-existing", "message-existing", "existing")
    queued = _queued_turn("queue-new", "message-new", "new").model_copy(
        update={"created_at": 2}
    )
    first_update = Notification(
        method="turn/queueUpdated",
        params=TurnQueueUpdatedParams(
            event_id=1,
            session_id="session-1",
            queue=PublicTurnQueue(items=[existing]),
            emitted_at=2,
        ).model_dump(mode="json", by_alias=True),
    )
    second_update = Notification(
        method="turn/queueUpdated",
        params=TurnQueueUpdatedParams(
            event_id=2,
            session_id="session-1",
            queue=PublicTurnQueue(items=[existing]),
            emitted_at=3,
        ).model_dump(mode="json", by_alias=True),
    )

    projection.consume(first_update)
    projection.track_queued_turn(queued, session_id="session-1")

    assert [item.id for item in projection.state.turn_queue.items] == [
        existing.id,
        queued.id,
    ]

    projection.consume(second_update)
    projection.track_queued_turn(queued, session_id="session-1")

    assert [item.id for item in projection.state.turn_queue.items] == [existing.id]


def test_started_turn_prevents_stale_enqueue_reconciliation() -> None:
    projection = _projection()
    queued = _queued_turn("queue-1", "message-1", "queued")
    projection.begin_turn(
        PublicTurn(
            id="turn-1",
            session_id="session-1",
            status=PublicTurnStatus.IN_PROGRESS,
            started_at=2,
            queue_item_id=queued.id,
        )
    )

    projection.track_queued_turn(queued, session_id="session-1")

    assert projection.state.turn_queue.items == []


def test_late_turn_start_response_does_not_reopen_a_terminated_turn() -> None:
    projection = _projection()
    started = PublicTurn(
        id="turn-1",
        session_id="session-1",
        status=PublicTurnStatus.IN_PROGRESS,
        started_at=2,
    )
    interrupted = started.model_copy(
        update={"status": PublicTurnStatus.INTERRUPTED, "completed_at": 3}
    )
    projection.consume(
        Notification(
            method="turn/completed",
            params=TurnCompletedParams(
                event_id=1, session_id="session-1", turn=interrupted, emitted_at=3
            ).model_dump(mode="json", by_alias=True),
        )
    )

    projection.begin_turn(started)

    assert projection.state.turns == [interrupted]


def test_live_snapshot_preserves_loaded_history_and_turn_prefixes() -> None:
    history = [
        PublicMessageEntry(
            id=f"message-{index}",
            session_id="session-1",
            turn_id=f"turn-{index}",
            role="assistant",
            content=[TextContentBlock(text=str(index))],
            generation_status=PublicEntryGenerationStatus.COMPLETED,
            created_at=index + 1,
            updated_at=index + 1,
        )
        for index in range(250)
    ]
    turns = [
        PublicTurn(
            id=f"turn-{index}",
            session_id="session-1",
            status=PublicTurnStatus.COMPLETED,
            started_at=index + 1,
            completed_at=index + 1,
        )
        for index in range(250)
    ]
    state = _projection().state.model_copy(
        update={
            "history": history,
            "history_before_cursor": "before-loaded-history",
            "turns": turns,
        },
        deep=True,
    )
    projection = ClientProjection(state)
    retrying = PublicRetryState(
        turn_id=turns[-1].id,
        category=PublicRetryCategory.RATE_LIMITED,
        detail="HTTP 429",
    )
    snapshot = state.model_copy(
        update={
            "event_id": 1,
            "history": history[-200:],
            "history_before_cursor": history[-200].id,
            "turns": turns[-200:],
            "retrying": retrying,
        },
        deep=True,
    )

    event = projection.consume(
        Notification(
            method="session/snapshot",
            params={
                "eventId": 1,
                "sessionId": "session-1",
                "emittedAt": 1,
                "state": snapshot.model_dump(mode="json", by_alias=True),
            },
        )
    )

    assert isinstance(event, SessionSnapshot)
    assert [entry.id for entry in projection.history] == [entry.id for entry in history]
    assert projection.history_before_cursor == "before-loaded-history"
    assert [turn.id for turn in projection.state.turns or []] == [
        turn.id for turn in turns
    ]
    assert projection.state.retrying == retrying


def _read_call() -> ToolCallEvent:
    return ToolCallEvent(
        tool_call_id="tool-1",
        tool_name="read_file",
        tool_class=ReadFile,
        args=ReadFileArgs(file_path="README.md"),
        presentation=ToolCallPresentation(
            kind=ToolEffectKind.TOOL,
            display=EffectCallDisplay(
                summary="Reading README.md", status_text="Reading"
            ),
        ),
    )


def test_private_runtime_events_are_not_mirrored_to_public_history() -> None:
    projector = EventProjector("session-1", "turn-1")

    assert projector.project(PrivateRuntimeEvent(secret="do not expose")) == []
    assert projector.history == []


def test_streamed_tool_output_stops_at_the_cap() -> None:
    projector = EventProjector("session-1", "turn-1")
    projector.project(_read_call())
    chunk = "x" * (EFFECT_OUTPUT_TEXT_MAX_CHARS // 2 + 1)

    for _ in range(3):
        projector.project(
            ToolStreamEvent(tool_call_id="tool-1", tool_name="read_file", message=chunk)
        )

    entry = projector.history[0]
    assert isinstance(entry, PublicEffectEntry)
    assert isinstance(entry.state, RunningEffectState)
    assert entry.state.output_text == (
        f"{'x' * EFFECT_OUTPUT_TEXT_MAX_CHARS}{TRUNCATION_MARKER}"
    )


def test_directly_completed_effect_is_capped() -> None:
    projector = EventProjector("session-1", "turn-1")
    projector.project(_read_call())

    projector.complete_effect(
        "tool-1",
        CompletedEffectState(
            output={"stdout": "x" * (EFFECT_OUTPUT_TEXT_MAX_CHARS * 2)},
            output_text="x" * (EFFECT_OUTPUT_TEXT_MAX_CHARS * 2),
            display=EffectResultDisplay(success=True, message="done"),
        ),
    )

    entry = projector.history[0]
    assert isinstance(entry, PublicEffectEntry)
    assert isinstance(entry.state, CompletedEffectState)
    capped = f"{'x' * EFFECT_OUTPUT_TEXT_MAX_CHARS}{TRUNCATION_MARKER}"
    assert entry.state.output_text == capped
    assert entry.state.output == {"stdout": capped}


def test_paged_history_and_callback_redelivery_share_one_identity_index() -> None:
    projector = EventProjector("session-1", "turn-1")
    projector.project(_read_call())
    read_entry = projector.history[0]
    assert isinstance(read_entry, PublicEffectEntry)
    callback = PublicCallbackEntry(
        id="callback:callback-1",
        session_id="session-1",
        turn_id="turn-1",
        callback_id="callback-1",
        title="Allow read_file?",
        generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
        created_at=1,
        updated_at=1,
        detail=ApprovalCallbackDetail(
            effect=read_entry.detail, related_entry_id="tool-1"
        ),
        state=OpenCallbackState(),
        related_entry_id="tool-1",
    )
    projection = _projection()
    projection.state.active_callbacks.append(callback)

    assert projection.ensure_callback(callback)
    assert projection.state.active_callbacks == [callback]

    projection.prepend_history_page([callback])

    assert projection.history == [callback]
    assert not projection.ensure_callback(callback)


def test_paged_history_rejects_conflicting_duplicate_identity() -> None:
    entry = PublicMessageEntry(
        id="user-1",
        session_id="session-1",
        role="user",
        content=[TextContentBlock(text="original")],
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        created_at=1,
        updated_at=1,
    )
    projection = _projection()
    projection.prepend_history_page([entry])
    conflicting = entry.model_copy(
        update={"content": [TextContentBlock(text="different")]}
    )

    with pytest.raises(ValueError, match="Conflicting paged history entry"):
        projection.prepend_history_page([conflicting])


def _paged_message(entry_id: str, text: str) -> PublicMessageEntry:
    return PublicMessageEntry(
        id=entry_id,
        session_id="session-1",
        role="user",
        content=[TextContentBlock(text=text)],
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        created_at=1,
        updated_at=1,
    )


def test_a_page_that_repeats_an_entry_the_projection_holds_adds_the_others() -> None:
    held = _paged_message("user-2", "held")
    projection = _projection()
    projection.prepend_history_page([held])

    projection.prepend_history_page([_paged_message("user-1", "older"), held])

    assert [entry.id for entry in projection.history] == ["user-1", "user-2"]


def test_a_page_with_a_conflicting_entry_adds_none_of_its_entries() -> None:
    held = _paged_message("user-2", "held")
    projection = _projection()
    projection.prepend_history_page([held])
    page: list[PublicHistoryEntry] = [
        _paged_message("user-1", "older"),
        _paged_message("user-2", "other"),
    ]

    with pytest.raises(ValueError, match="Conflicting paged history entry"):
        projection.prepend_history_page(page)

    assert [entry.id for entry in projection.history] == ["user-2"]
    projection.prepend_history_page([_paged_message("user-1", "older")])
    assert [entry.id for entry in projection.history] == ["user-1", "user-2"]


def test_preview_and_title_updates_reduce_to_snapshot_metadata() -> None:
    projector = EventProjector("session-1", "turn-1")
    projection = _projection()
    updates = [
        *projector.project(
            UserMessageEvent(content="First prompt", message_id="user-1")
        ),
        *projector.project(
            SessionTitleUpdatedEvent(title="A useful title", session_id="session-1")
        ),
    ]

    for event_id, update in enumerate(updates, start=1):
        projection.consume(_notification(event_id, update))

    assert projection.state.session.preview == "First prompt"
    assert projection.state.session.title == "A useful title"


def test_user_message_projection_preserves_images_and_display_metadata() -> None:
    projector = EventProjector("session-1", "turn-1")
    metadata = UserDisplayContent(
        version="1.0.0",
        host="mistral-vscode",
        content=[{"type": "workspace_mention", "name": "app.py"}],
    )

    projector.project(
        UserMessageEvent(
            content="Look at app.py",
            message_id="user-1",
            images=[
                ImageAttachment(
                    source=InlineImageSource(data="aW1hZ2U="),
                    alias="diagram.png",
                    mime_type="image/png",
                )
            ],
            user_display_content=metadata,
        )
    )

    entry = projector.history[0]
    assert isinstance(entry, PublicMessageEntry)
    assert [image.alias for image in entry.images] == ["diagram.png"]
    assert entry.user_display_content == metadata


def test_user_message_projection_preserves_structured_resources() -> None:
    projector = EventProjector("session-1", "turn-1")

    projector.project(
        UserMessageEvent(
            content="Review the reference",
            message_id="user-resource",
            resources=[
                UserResourceLink(
                    uri="file:///workspace/spec.md",
                    media_type="text/markdown",
                    title="Specification",
                )
            ],
        )
    )

    entry = projector.history[0]
    assert isinstance(entry, PublicMessageEntry)
    assert entry.text == "Review the reference"
    resource = next(
        block for block in entry.content if isinstance(block, ResourceContentBlock)
    )
    assert resource.resource.uri == "file:///workspace/spec.md"
    assert isinstance(resource.resource, UserResourceLink)
    assert resource.resource.title == "Specification"


def test_streaming_message_is_added_patched_and_frozen() -> None:
    projector = EventProjector("session-1", "turn-1")
    added = projector.project(AssistantEvent(content="hell", message_id="message-1"))
    patched = projector.project(AssistantEvent(content="o", message_id="message-1"))
    completed = projector.finalize()

    assert added[0].method == "history/entryAdded"
    assert patched[0].method == "history/entryUpdated"
    assert completed[0].method == "history/entryUpdated"
    assert projector.history[0].generation_status == "completed"

    projection = _projection()
    projection.consume(_notification(1, added[0]))
    projection.consume(_notification(2, patched[0]))
    projection.consume(_notification(3, completed[0]))
    entry = projection.history[0]
    assert isinstance(entry, PublicMessageEntry)
    assert entry.text == "hello"

    with pytest.raises(ValueError, match="frozen"):
        projection.consume(_notification(4, patched[0]))


@pytest.mark.parametrize(
    ("input_fields", "input_patch"),
    [
        pytest.param(
            {},
            JsonPatchOperation(op="add", path="/inputEntryId", value="steer-1"),
            id="legacy-omitted-add",
        ),
        pytest.param(
            {"inputEntryId": None},
            JsonPatchOperation(op="replace", path="/inputEntryId", value="steer-1"),
            id="nullable-replace",
        ),
    ],
)
def test_history_patch_links_legacy_and_nullable_input_entry_id(
    input_fields: dict[str, JsonValue], input_patch: JsonPatchOperation
) -> None:
    """*Prepare*: A streaming entry from an older or current server.
    *Do*: Apply the server's add or replace patch to link its input.
    *Assert*: Both wire forms update the client projection without losing content.
    """
    # Prepare
    projection = _projection()
    projection.consume(
        Notification(
            method="history/entryAdded",
            params={
                "eventId": 1,
                "sessionId": "session-1",
                "emittedAt": 1,
                "entry": {
                    "type": "message",
                    "id": "assistant-1",
                    "sessionId": "session-1",
                    "turnId": "turn-1",
                    "createdAt": 1,
                    "updatedAt": 1,
                    "generationStatus": "in_progress",
                    "role": "assistant",
                    "content": [{"type": "text", "text": "hello"}],
                    "relatedEntryId": None,
                    **input_fields,
                },
            },
        )
    )

    # Do
    event = projection.consume(
        Notification(
            method="history/entryUpdated",
            params={
                "eventId": 2,
                "sessionId": "session-1",
                "emittedAt": 2,
                "entryId": "assistant-1",
                "patch": [input_patch.model_dump(mode="json", by_alias=True)],
            },
        )
    )

    # Assert
    assert isinstance(event, HistoryEntryUpdated)
    assert event.previous.input_entry_id is None
    assert event.entry.input_entry_id == "steer-1"
    entry = projection.history[0]
    assert isinstance(entry, PublicMessageEntry)
    assert entry.input_entry_id == "steer-1"
    assert entry.text == "hello"
    assert entry.related_entry_id is None
    assert projection.last_event_id == 2


def test_in_progress_entry_identity_is_frozen() -> None:
    projector = EventProjector("session-1", "turn-1")
    projector.project(AssistantEvent(content="hello", message_id="message-1"))

    with pytest.raises(ValueError, match="identity is frozen"):
        projector._patch(
            "message-1",
            [JsonPatchOperation(op="replace", path="/turnId", value="turn-2")],
        )

    assert projector.history[0].turn_id == "turn-1"


def test_event_sequence_rejects_gaps_and_read_resynchronizes() -> None:
    projector = EventProjector("session-1", "turn-1")
    added = projector.project(AssistantEvent(content="hello", message_id="message-1"))
    projection = _projection()
    projection.consume(_notification(1, added[0]))

    with pytest.raises(EventSequenceError, match="expected 2, received 3"):
        projection.consume(_notification(3, added[0]))

    state = projection.state.model_copy(update={"event_id": 3})
    with pytest.raises(EventSequenceError, match="expected 2, received 3"):
        projection.consume(
            Notification(
                method="session/snapshot",
                params={
                    "eventId": 3,
                    "sessionId": "session-1",
                    "emittedAt": 3,
                    "state": state.model_dump(mode="json", by_alias=True),
                },
            )
        )

    projection.replace_state(state)
    added_after_resync = projector.project(
        AssistantEvent(content="again", message_id="message-2")
    )
    assert isinstance(
        projection.consume(_notification(4, added_after_resync[0])), HistoryEntryAdded
    )


def test_session_handoff_atomically_replaces_projection_and_watermark() -> None:
    projection = _projection()
    replacement = PublicSessionState(
        event_id=1,
        session=PublicSession(
            id="session-2", status=IdleSessionStatus(), created_at=2, updated_at=2
        ),
        history=[],
        turns=[],
        active_callbacks=[],
    )

    event = projection.consume(
        Notification(
            method="session/compacted",
            params={
                "eventId": 1,
                "sessionId": "session-2",
                "oldSessionId": "session-1",
                "emittedAt": 2,
                "state": replacement.model_dump(mode="json", by_alias=True),
                "sessionLog": {"enabled": False},
                "summaryLength": 42,
            },
        )
    )

    assert isinstance(event, SessionCompacted)
    assert projection.state.session.id == "session-2"
    assert projection.state.event_id == 1


def test_stats_notification_updates_snapshot_token_usage() -> None:
    projection = _projection()

    event = projection.consume(
        Notification(
            method="session/statsUpdated",
            params={
                "eventId": 1,
                "sessionId": "session-1",
                "emittedAt": 2,
                "contextWindow": 100,
                "stats": {
                    "sessionPromptTokens": 12,
                    "sessionCompletionTokens": 8,
                    "sessionCachedTokens": 5,
                    "lastTurnCachedTokens": 3,
                },
            },
        )
    )

    usage = projection.state.session.token_usage
    assert usage is not None
    assert usage.input_tokens == 12
    assert usage.output_tokens == 8
    assert usage.total_tokens == 20
    assert isinstance(event, StatsUpdated)
    assert event.params.stats.session_cached_tokens == 5
    assert event.params.stats.last_turn_cached_tokens == 3


@pytest.mark.parametrize("event_id", [0, -1, True])
def test_event_sequence_requires_positive_integer_ids(event_id: int | bool) -> None:
    projection = _projection()
    projector = EventProjector("session-1", "turn-1")
    added = projector.project(AssistantEvent(content="hello", message_id="message-1"))

    with pytest.raises((EventSequenceError, ValidationError)):
        notification = _notification(1, added[0])
        notification.params["eventId"] = event_id
        projection.consume(notification)


def test_event_sequence_requires_one_after_initial_watermark() -> None:
    projection = _projection()
    projector = EventProjector("session-1", "turn-1")
    added = projector.project(AssistantEvent(content="hello", message_id="message-1"))

    with pytest.raises(EventSequenceError, match="expected 1, received 2"):
        projection.consume(_notification(2, added[0]))


def test_event_sequence_rejects_notifications_for_another_session() -> None:
    projection = _projection()
    projector = EventProjector("session-1", "turn-1")
    added = projector.project(AssistantEvent(content="hello", message_id="message-1"))

    with pytest.raises(EventSequenceError, match="session-2.*session-1"):
        notification = _notification(1, added[0])
        notification.params["sessionId"] = "session-2"
        projection.consume(notification)


def test_snapshot_requires_matching_session_and_watermark() -> None:
    projection = _projection()
    state = projection.state.model_copy(update={"event_id": 1})

    with pytest.raises(EventSequenceError, match="watermark"):
        projection.consume(
            Notification(
                method="session/snapshot",
                params={
                    "eventId": 1,
                    "sessionId": "session-1",
                    "emittedAt": 1,
                    "state": state.model_copy(update={"event_id": 2}).model_dump(
                        mode="json", by_alias=True
                    ),
                },
            )
        )

    with pytest.raises(EventSequenceError, match="snapshot session"):
        projection.consume(
            Notification(
                method="session/snapshot",
                params={
                    "eventId": 1,
                    "sessionId": "session-1",
                    "emittedAt": 1,
                    "state": state.model_copy(
                        update={
                            "session": state.session.model_copy(
                                update={"id": "session-2"}
                            )
                        }
                    ).model_dump(mode="json", by_alias=True),
                },
            )
        )

    projection.replace_state(state)
    with pytest.raises(EventSequenceError, match="watermark"):
        projection.consume(
            Notification(
                method="session/snapshot",
                params={
                    "eventId": 1,
                    "sessionId": "session-1",
                    "emittedAt": 1,
                    "state": state.model_copy(update={"event_id": 2}).model_dump(
                        mode="json", by_alias=True
                    ),
                },
            )
        )


@pytest.mark.parametrize("method", ["future/resourceUpdated", "unknown/event"])
def test_unknown_notifications_fail_strictly(method: str) -> None:
    projection = _projection()

    with pytest.raises(UnknownNotificationError, match=method):
        projection.consume(Notification(method=method, params={"revision": 1}))
