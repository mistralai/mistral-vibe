"""How reads, ``flush_events`` and compaction replies order against the Session API stream."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any, cast

import pytest

from mistralai_vibe_local_harness.protocol import (
    RustCompletionResult,
    RustCompletionSucceededEvent,
    RustTextContentBlock,
    RustTokenUsage,
)
from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    CompletedTermination,
    PageRequest as ApiPageRequest,
    RetryState,
    SessionRetryUpdatedEvent,
    ToolResultHistoryEntry,
    TurnStartedEvent,
    TurnState,
    TurnTerminatedEvent,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    EventsReadParams,
    SessionReadParams as ApiSessionReadParams,
)
from mistralai_vibe_local_harness.vibe import _local_actions
from mistralai_vibe_local_harness.vibe._session_api_events import SessionApiEventLog
from mistralai_vibe_local_harness.vibe._session_api_extensions import (
    NOTICE,
    TURN_QUEUE_UPDATED,
    VibeExtensionEvent,
)
from tests.app_server._session_api_harness import (
    ApiAdapter,
    api_adapter,
    api_transport,
    forwarding,
    until,
    use_model_calling_one_tool,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._session_api_streams import SessionApiStreams
from vibe.app_server._session_backend_port import SessionBackendEvent
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
)
from vibe.app_server.events import (
    ServerWarning,
    SessionUpdated,
    TurnCompleted,
    TurnQueueUpdated,
    TurnRetrying,
    TurnStarted,
)
from vibe.app_server.models import (
    PublicCheckpointEntry,
    PublicEffectEntry,
    SessionTextContentBlock,
    TextContentBlock,
    TurnUserInputEntry,
)
from vibe.app_server.protocol import (
    ApprovalPolicySwitchParams,
    PageRequest,
    SessionCompactParams,
    SessionReadParams,
    SessionTitleUpdateParams,
    TurnEnqueueParams,
    TurnStartParams,
)

USAGE = RustTokenUsage(input_tokens=10, output_tokens=5, total_tokens=15)


@pytest.fixture
def model_gate(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """A model that answers every call, agent or compaction, once the gate is open."""
    gate = asyncio.Event()
    gate.set()

    async def execute_completion(
        action: Any, _messages: Any, _tools: Any, _config: Any, **_kwargs: Any
    ) -> RustCompletionSucceededEvent:
        await gate.wait()
        return RustCompletionSucceededEvent(
            action_id=action.action_id,
            result=RustCompletionResult(
                parts=[RustTextContentBlock(text="answer")],
                finish_reason="stop",
                usage=USAGE,
            ),
        )

    monkeypatch.setattr(_local_actions, "execute_completion", execute_completion)
    return gate


def _of_type[EventT](
    events: list[SessionBackendEvent], event_type: type[EventT]
) -> list[EventT]:
    return [e.event for e in events if isinstance(e.event, event_type)]


async def _answer_one_turn(
    adapter: UnifiedHarnessBackendAdapter, forwarded: list[SessionBackendEvent]
) -> None:
    """Run one Turn to its end, so the Session has a Runtime that can compact."""
    await adapter.start_turn(
        TurnStartParams(
            session_id=adapter.session_id, message=[TextContentBlock(text="Hi")]
        )
    )
    await until(lambda: bool(_of_type(forwarded, TurnCompleted)))
    await adapter.flush_events()


async def _rename(harness: ApiAdapter, title: str) -> None:
    await harness.host.rename(
        SessionTitleUpdateParams(session_id=harness.adapter.session_id, title=title)
    )


async def _last_api_event_id(adapter: UnifiedHarnessBackendAdapter) -> str:
    """The Session API's last event ID, once every Runtime update is in its log."""
    _, extensions = await api_transport(adapter).read_with_extensions(
        ApiSessionReadParams(session_id=adapter.session_id)
    )
    return extensions.last_event_id


async def _batches_until(
    adapter: UnifiedHarnessBackendAdapter, after_event_id: str, last_event_id: str
) -> list[list[tuple[type, str | None]]]:
    """The stream batches after ``after_event_id`` up to the one holding ``last_event_id``.

    Each batch is listed as its items' kinds: the item class and its
    ``vibe.*`` type, if any.
    """
    stream = api_transport(adapter).read_stream(
        EventsReadParams(session_id=adapter.session_id, after_event_id=after_event_id)
    )
    batches: list[list[tuple[type, str | None]]] = []
    try:
        async with asyncio.timeout(5):
            async for batch in stream:
                batches.append([
                    (type(item), getattr(item, "type", None)) for item in batch.events
                ])
                if any(item.event_id == last_event_id for item in batch.events):
                    return batches
    finally:
        await stream.aclose()  # type: ignore[attr-defined]
    raise AssertionError(f"the stream ended before {last_event_id}")


@pytest.mark.asyncio
async def test_a_read_replies_with_the_cursor_of_the_batch_holding_its_bookmark(
    tmp_path: Path, model_gate: asyncio.Event, process_services: ProcessServices
) -> None:
    """*Prepare*: A subscribed adapter whose stream is paused right after it
        yielded the client event of a first rename's batch, before marking
        that batch published.
    *Do*: Read, rename again, then let the stream publish the second batch
        before the read resumes.
    *Assert*: The read waited for its own batch and replies with the cursor
        that batch ended on and the state of that moment, not the later
        cursor of the second rename.
    """
    # Prepare
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        first_pending = asyncio.ensure_future(anext(harness.events))
        await until(lambda: adapter._events_subscribed)
        await _rename(harness, "first")
        first = await asyncio.wait_for(first_pending, timeout=5)

        # Do
        reading = asyncio.create_task(
            adapter.read(SessionReadParams(session_id=adapter.session_id))
        )
        api_path = adapter._api_path
        assert api_path is not None
        await until(lambda: bool(api_path._pending_reads))
        waited = not reading.done()
        await _rename(harness, "second")
        await _last_api_event_id(adapter)
        second = await asyncio.wait_for(anext(harness.events), timeout=5)
        response = await asyncio.wait_for(reading, timeout=5)

        # Assert
        assert waited
        assert isinstance(first.event, SessionUpdated)
        assert isinstance(second.event, SessionUpdated)
        assert first.event_id is not None and second.event_id is not None
        assert second.event_id > first.event_id
        assert adapter._event_id == second.event_id
        assert response.state.session.title == "first"
        assert response.last_event_id == first.event_id
        assert response.state.event_id == first.event_id
        assert not api_path._pending_reads


@pytest.mark.asyncio
async def test_a_policy_switch_reaches_the_client_with_the_policy_it_picked(
    tmp_path: Path, model_gate: asyncio.Event, process_services: ProcessServices
) -> None:
    """*Prepare*: A subscribed adapter whose events are forwarded, after one Turn.
    *Do*: Switch the approval policy twice, flushing events after each switch.
    *Assert*: After each switch, the last ``SessionUpdated`` carries the policy
        just picked, not the one picked before it.
    """
    # Prepare
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        async with forwarding(harness) as forwarded:
            await _answer_one_turn(adapter, forwarded)
            for policy in ("auto-approve", "accept-edits"):
                # Do
                await adapter.switch_approval_policy(
                    ApprovalPolicySwitchParams(
                        session_id=adapter.session_id, approval_policy=policy
                    )
                )
                await adapter.flush_events()

                # Assert
                updates = _of_type(forwarded, SessionUpdated)
                assert updates[-1].session.approval_policy is not None
                assert updates[-1].session.approval_policy.name == policy


@pytest.mark.asyncio
async def test_flush_events_returns_before_anyone_consumes_the_stream(
    tmp_path: Path, model_gate: asyncio.Event, process_services: ProcessServices
) -> None:
    """*Prepare*: A subscribed adapter whose events nobody iterates yet, and a
        Runtime update the stream has not published.
    *Do*: Flush events.
    *Assert*: The flush returns at once instead of waiting for a stream that
        has not started.
    """
    # Prepare
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        await _rename(harness, "unpublished")
        last_event_id = await _last_api_event_id(adapter)
        assert adapter._api_path is not None
        streams = adapter._api_path._streams
        assert streams is not None
        assert not streams.is_observed(adapter.session_id, last_event_id)

        # Do
        await asyncio.wait_for(adapter.flush_events(), timeout=0.5)

        # Assert
        assert not adapter._events_subscribed


async def _publish_notice(
    harness: ApiAdapter, forwarded: list[SessionBackendEvent]
) -> None:
    """A Runtime notice: its batch holds one ``vibe.notice`` and no API event."""
    del forwarded
    harness.adapter._session.publish_notice("a plugin source is gone")


async def _enqueue_behind_a_running_turn(
    harness: ApiAdapter, forwarded: list[SessionBackendEvent]
) -> None:
    """A queue change: its batch holds one ``vibe.turn_queue_updated``."""
    adapter = harness.adapter
    await adapter.start_turn(
        TurnStartParams(
            session_id=adapter.session_id, message=[TextContentBlock(text="Hi")]
        )
    )
    await until(lambda: bool(_of_type(forwarded, TurnStarted)))
    await adapter.flush_events()
    enqueued = await adapter.enqueue_turn(
        TurnEnqueueParams(
            session_id=adapter.session_id,
            entries=[
                TurnUserInputEntry(content=[SessionTextContentBlock(text="queued")])
            ],
        )
    )
    assert enqueued.after_response is not None
    enqueued.after_response()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("publish", "item_type", "client_event"),
    [pytest.param(_publish_notice, NOTICE, ServerWarning, id="notice")],
)
async def test_flush_events_returns_after_a_batch_of_only_vibe_items(
    tmp_path: Path,
    model_gate: asyncio.Event,
    publish: Callable[[ApiAdapter, list[SessionBackendEvent]], Awaitable[None]],
    item_type: str,
    client_event: type,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A subscribed adapter whose events are forwarded, with the model
        held so a running Turn stays running.
    *Do*: Cause a Runtime update whose batch holds only one ``vibe.*`` item
        (a notice, or a queue change), then flush events.
    *Assert*: The batch counts as published: the flush returns, after the
        item's client event went out.
    """
    # Prepare
    model_gate.clear()
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        try:
            async with forwarding(harness) as forwarded:
                await adapter.flush_events()
                before = await _last_api_event_id(adapter)

                # Do
                await publish(harness, forwarded)
                await asyncio.wait_for(adapter.flush_events(), timeout=2)

                # Assert
                last_event_id = await _last_api_event_id(adapter)
                batches = await _batches_until(adapter, before, last_event_id)
                assert batches[-1] == [(VibeExtensionEvent, item_type)]
                assert len(_of_type(forwarded, client_event)) == 1
        finally:
            model_gate.set()


@pytest.mark.asyncio
async def test_a_prompt_queued_behind_a_running_turn_reaches_the_client_once(
    tmp_path: Path, model_gate: asyncio.Event, process_services: ProcessServices
) -> None:
    """*Prepare*: A subscribed adapter whose events are forwarded, with the model
        held so a running Turn stays running.
    *Do*: Queue a prompt, then flush events.
    *Assert*: The app server's queue sends one ``turn/queueUpdated`` holding the
        prompt, the flush returns, and the runtime sends no queue item of its own.
    """
    # Prepare
    model_gate.clear()
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        try:
            async with forwarding(harness) as forwarded:
                await adapter.flush_events()
                before = await _last_api_event_id(adapter)

                # Do
                await _enqueue_behind_a_running_turn(harness, forwarded)
                await until(lambda: bool(_of_type(forwarded, TurnQueueUpdated)))
                await asyncio.wait_for(adapter.flush_events(), timeout=2)

                # Assert
                updates = _of_type(forwarded, TurnQueueUpdated)
                assert len(updates) == 1
                assert [item.id for item in updates[0].queue.items] == [
                    adapter._public_prompt_queue().items[0].id
                ]
                last_event_id = await _last_api_event_id(adapter)
                batches = await _batches_until(adapter, before, last_event_id)
                assert (VibeExtensionEvent, TURN_QUEUE_UPDATED) not in [
                    item for batch in batches for item in batch
                ]
        finally:
            model_gate.set()


@pytest.mark.asyncio
async def test_a_stale_compaction_callback_cannot_release_a_newer_compaction(
    tmp_path: Path, model_gate: asyncio.Event, process_services: ProcessServices
) -> None:
    """*Prepare*: A forwarded adapter with one answered Turn, a first compaction
        already replied to, and a second compaction whose reply is pending.
    *Do*: Repeat both callbacks of the first compaction.
    *Assert*: The second compaction's updates stay held until its own reply
        is sent.
    """
    # Prepare
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        params = SessionCompactParams(session_id=adapter.session_id)
        async with forwarding(harness) as forwarded:
            await _answer_one_turn(adapter, forwarded)
            first = await adapter.compact(params)
            assert first.after_response is not None
            assert first.on_response_abandoned is not None
            first.after_response()
            await adapter.flush_events()
            second = await adapter.compact(params)
            assert second.after_response is not None
            delivered_before_release = len(forwarded)

            # Do
            first.after_response()
            first.on_response_abandoned()
            await asyncio.wait_for(adapter.flush_events(), timeout=1)

            # Assert
            assert adapter._api_path is not None
            assert not adapter._api_path._events_released.is_set()
            assert len(forwarded) == delivered_before_release
            second.after_response()
            await asyncio.wait_for(adapter.flush_events(), timeout=2)
            assert len(forwarded) > delivered_before_release


@pytest.mark.asyncio
async def test_a_read_whose_page_edge_splits_a_tool_still_shows_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A Session whose Turn called one tool, then answered.
    *Do*: Read it with a page as long as the Session API entries from the
        tool's result to the end.
    *Assert*: The tool is in the reply: the page edge fell between the tool's
        call and its result, and the read took the call too.
    """
    # Prepare
    use_model_calling_one_tool(monkeypatch)
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        async with forwarding(harness) as forwarded:
            await _answer_one_turn(adapter, forwarded)
        entries = await _api_history(adapter)
        [result] = [
            index
            for index, entry in enumerate(entries)
            if isinstance(entry, ToolResultHistoryEntry)
        ]
        limit = len(entries) - result

        # Do
        response = await adapter.read(
            SessionReadParams(
                session_id=adapter.session_id, history=PageRequest(limit=limit)
            )
        )

    # Assert
    history = response.state.history or []
    assert any(isinstance(entry, PublicEffectEntry) for entry in history)


@pytest.mark.asyncio
async def test_a_split_tool_read_keeps_the_call_when_the_session_moves_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A Session whose Turn called one tool, then answered, and an
        entry the Session adds just after the read's first page.
    *Do*: Read it with a page edge between the tool's call and its result.
    *Assert*: The tool is in the reply: the read took the entry just before
        its own page edge, not one more of the latest entries.
    """
    # Prepare
    use_model_calling_one_tool(monkeypatch)
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        async with forwarding(harness) as forwarded:
            await _answer_one_turn(adapter, forwarded)
        entries = await _api_history(adapter)
        [result] = [
            index
            for index, entry in enumerate(entries)
            if isinstance(entry, ToolResultHistoryEntry)
        ]
        limit = len(entries) - result
        transport = api_transport(adapter)
        read_with_extensions = transport.read_with_extensions
        runtime = harness.runtime_session._runtime
        assert runtime is not None
        appended = False

        async def read_then_append(params: Any) -> Any:
            nonlocal appended
            read = await read_with_extensions(params)
            if not appended:
                appended = True
                await runtime.append_public_history_entries([
                    _message("message-after-read")
                ])
            return read

        monkeypatch.setattr(transport, "read_with_extensions", read_then_append)

        # Do
        response = await adapter.read(
            SessionReadParams(
                session_id=adapter.session_id, history=PageRequest(limit=limit)
            )
        )

    # Assert
    assert appended
    history = response.state.history or []
    assert any(isinstance(entry, PublicEffectEntry) for entry in history)


def _message(entry_id: str) -> dict[str, Any]:
    return {
        "type": "message",
        "id": entry_id,
        "createdAt": 1,
        "updatedAt": 1,
        "generationStatus": "completed",
        "role": "assistant",
        "content": [{"type": "text", "text": "Added after the read"}],
    }


async def _api_history(adapter: UnifiedHarnessBackendAdapter) -> list[Any]:
    """Every Session API history entry of the Session, oldest first."""
    read, _ = await api_transport(adapter).read_with_extensions(
        ApiSessionReadParams(
            session_id=adapter.session_id,
            history=ApiPageRequest(limit=1_000, direction="forward"),
        )
    )
    assert read.state.history is not None
    return list(read.state.history.items)


@pytest.mark.asyncio
async def test_a_compaction_after_the_stream_ended_replies_with_its_checkpoint(
    tmp_path: Path, model_gate: asyncio.Event, process_services: ProcessServices
) -> None:
    """*Prepare*: An adapter with one answered Turn whose event stream ended,
        so it keeps the state it translated last.
    *Do*: Compact.
    *Assert*: The reply's history ends with the compaction's checkpoint: the
        reply is read again, since no stream moved the kept state on.
    """
    # Prepare
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        async with forwarding(harness) as forwarded:
            await _answer_one_turn(adapter, forwarded)
        await until(lambda: not adapter._events_subscribed)
        assert adapter._translated_state is not None

        # Do
        result = await adapter.compact(
            SessionCompactParams(session_id=adapter.session_id)
        )

    # Assert
    history = result.response.state.history or []
    assert history
    assert isinstance(history[-1], PublicCheckpointEntry)
    assert history[-1].kind == "compaction"


@pytest.mark.asyncio
async def test_a_read_whose_bookmark_is_a_dropped_retry_replies_before_the_turn_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A subscribed adapter whose stream pump is held, and a log
        holding a Turn's start then a provider retry.
    *Do*: Read, so the read's bookmark is the retry's event; end the Turn,
        which drops the retry from the log; then release the pump.
    *Assert*: The read replies, with the cursor of the Turn's start: after
        what it includes, before the Turn's end. The client never gets the
        dropped retry.
    """
    # Prepare
    pump_released = _hold_stream_pump(monkeypatch)
    running = TurnState(id="turn-retry", status="running", started_at=1)
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        api_path = adapter._api_path
        assert api_path is not None
        log = api_transport(adapter)._log
        await _append_a_turn_waiting_for_a_retry(log, running)
        async with forwarding(harness) as forwarded:
            # Do
            reading = asyncio.create_task(
                adapter.read(SessionReadParams(session_id=adapter.session_id))
            )
            await until(lambda: bool(api_path._pending_reads))
            await log.append([_turn_end(running)])
            pump_released.set()
            response = await asyncio.wait_for(reading, timeout=5)
            await until(
                lambda: any(isinstance(item.event, TurnCompleted) for item in forwarded)
            )

    # Assert
    started = next(item for item in forwarded if isinstance(item.event, TurnStarted))
    completed = next(
        item for item in forwarded if isinstance(item.event, TurnCompleted)
    )
    assert started.event_id is not None and completed.event_id is not None
    assert response.last_event_id is not None
    assert started.event_id <= response.last_event_id < completed.event_id
    assert not any(isinstance(item.event, TurnRetrying) for item in forwarded)
    assert not api_path._pending_reads


@pytest.mark.asyncio
async def test_a_flush_whose_bookmark_is_a_dropped_retry_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A subscribed adapter whose stream pump is held, and a log
        holding a Turn's start then a provider retry.
    *Do*: Flush the events, so the flush waits for the retry's event; end the
        Turn, which drops the retry from the log; then release the pump.
    *Assert*: The flush returns once the stream reaches the Turn's end.
    """
    # Prepare
    pump_released = _hold_stream_pump(monkeypatch)
    awaited: list[str] = []
    wait_observed = SessionApiStreams.wait_observed

    async def recording_wait_observed(
        streams: SessionApiStreams, session_id: str, event_id: str
    ) -> None:
        awaited.append(event_id)
        await wait_observed(streams, session_id, event_id)

    monkeypatch.setattr(SessionApiStreams, "wait_observed", recording_wait_observed)
    running = TurnState(id="turn-retry", status="running", started_at=1)
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        api_path = harness.adapter._api_path
        assert api_path is not None
        log = api_transport(harness.adapter)._log
        await _append_a_turn_waiting_for_a_retry(log, running)
        retry_event_id = log.last_event_id
        async with forwarding(harness):
            # Do
            flushing = asyncio.create_task(api_path.flush_events())
            await until(lambda: bool(awaited))
            await log.append([_turn_end(running)])
            pump_released.set()
            await asyncio.wait_for(flushing, timeout=5)

    # Assert
    assert awaited == [retry_event_id]


def _hold_stream_pump(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """Hold every event log follower before each read until the event is set."""
    pump_released = asyncio.Event()
    follow_appends = SessionApiEventLog.follow_appends

    async def held_follow_appends(
        log: SessionApiEventLog, after_event_id: str | None
    ) -> AsyncIterator[Any]:
        stream = cast(AsyncGenerator[Any], follow_appends(log, after_event_id))
        try:
            while True:
                await pump_released.wait()
                try:
                    batch = await anext(stream)
                except StopAsyncIteration:
                    return
                yield batch
        finally:
            await stream.aclose()

    monkeypatch.setattr(SessionApiEventLog, "follow_appends", held_follow_appends)
    return pump_released


async def _append_a_turn_waiting_for_a_retry(
    log: SessionApiEventLog, running: TurnState
) -> None:
    await log.append([TurnStartedEvent(turn=running)])
    await log.append([
        SessionRetryUpdatedEvent(
            retrying=RetryState(
                turn_id=running.id,
                call_id="call-1",
                category="rate_limited",
                detail="HTTP 429",
                retry_at=5_000,
                retry_attempt=1,
            )
        )
    ])


def _turn_end(running: TurnState) -> TurnTerminatedEvent:
    return TurnTerminatedEvent(
        turn=running.model_copy(
            update={
                "status": "terminated",
                "completed_at": 2,
                "termination": CompletedTermination(),
            }
        )
    )
