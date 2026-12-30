"""How reads, ``flush_events`` and compaction replies order against the Session API stream."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AsyncExitStack
from dataclasses import replace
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
    CheckpointHistoryEntry,
    CompletedTermination,
    HistoryEntryAddedEvent,
    PageRequest as ApiPageRequest,
    RetryState,
    SessionRetryUpdatedEvent,
    SessionUpdatedEvent,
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
    StreamEvent,
    StreamItem,
    VibeExtension,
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
    HistoryEntryAdded,
    HistoryEntryUpdated,
    ServerWarning,
    SessionUpdated,
    TurnCompleted,
    TurnQueueUpdated,
    TurnRetrying,
    TurnStarted,
)
from vibe.app_server.models import (
    EffectCallDisplay,
    GenericEffectDetail,
    PublicCheckpointEntry,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    PublicMessageEntry,
    RunningEffectState,
    SessionTextContentBlock,
    TextContentBlock,
    TurnUserInputEntry,
)
from vibe.app_server.protocol import (
    ApprovalPolicySwitchParams,
    PageRequest,
    SessionCompactParams,
    SessionHistoryListParams,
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
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model_gate: asyncio.Event,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A subscribed adapter whose stream pump is held before
        publishing a first rename's batch.
    *Do*: Rename once, read, rename again, then release the pump so both
        batches publish.
    *Assert*: The read waited for its own batch and replies with the cursor
        that batch ended on and the state of that moment, not the later
        cursor of the second rename.
    """
    # Prepare
    pump_released = _hold_stream_pump(monkeypatch)
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        first_pending = asyncio.ensure_future(anext(harness.events))
        await until(lambda: adapter._events_subscribed)
        await _rename(harness, "first")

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
        pump_released.set()
        first = await asyncio.wait_for(first_pending, timeout=5)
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
async def test_a_paginated_read_keeps_the_cursor_of_its_first_page(
    tmp_path: Path, model_gate: asyncio.Event, process_services: ProcessServices
) -> None:
    """*Prepare*: A subscribed adapter whose events are forwarded, with more
        history than a read's first page and a rename the stream published.
    *Do*: Read while a second rename is published as the read fetches an
        older page.
    *Assert*: The read replies with the state of its first page and the cursor
        of that page's bookmark, not the later cursor of the second rename.
    """
    # Prepare
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        async with forwarding(harness) as forwarded:
            for turn in range(1, 6):
                await adapter.start_turn(
                    TurnStartParams(
                        session_id=adapter.session_id,
                        message=[TextContentBlock(text=f"Hi {turn}")],
                    )
                )
                await until(
                    lambda turn=turn: len(_of_type(forwarded, TurnCompleted)) == turn
                )
            await _rename(harness, "first")
            await adapter.flush_events()
            first_cursor = adapter._event_id
            api_path = adapter._api_path
            assert api_path is not None
            history_page = api_path._history_page
            older_pages = 0

            async def advancing(session_id: str, page: ApiPageRequest) -> Any:
                nonlocal older_pages
                older_pages += 1
                if older_pages == 1:
                    await _rename(harness, "second")
                    await adapter.flush_events()
                return await history_page(session_id, page)

            api_path._history_page = advancing  # type: ignore[method-assign]

            # Do
            response = await adapter.read(
                SessionReadParams(session_id=adapter.session_id)
            )

            # Assert
            assert older_pages >= 1
            assert adapter._event_id > first_cursor
            assert response.state.session.title == "first"
            assert response.state.event_id == first_cursor
            assert response.last_event_id == first_cursor


@pytest.mark.asyncio
async def test_a_read_keeps_the_cursor_of_its_bookmark_while_its_first_page_returns(
    tmp_path: Path, model_gate: asyncio.Event, process_services: ProcessServices
) -> None:
    """*Prepare*: A subscribed adapter whose events are forwarded, with a
        rename the stream published.
    *Do*: Read while a second rename is published once the first page holds
        its state and bookmark, before it returns.
    *Assert*: The read replies with the state of its first page and the cursor
        that covered its bookmark, not the later cursor of the second rename.
    """
    # Prepare
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        async with forwarding(harness):
            await _rename(harness, "first")
            await adapter.flush_events()
            first_cursor = adapter._event_id
            api_path = adapter._api_path
            assert api_path is not None
            read_page = api_path._read_page
            pages = 0

            async def advancing(*args: Any, **kwargs: Any) -> Any:
                nonlocal pages
                page = await read_page(*args, **kwargs)
                pages += 1
                if pages == 1:
                    await _rename(harness, "second")
                    await adapter.flush_events()
                return page

            api_path._read_page = advancing  # type: ignore[method-assign]

            # Do
            response = await adapter.read(
                SessionReadParams(session_id=adapter.session_id)
            )

            # Assert
            assert pages >= 1
            assert adapter._event_id > first_cursor
            assert response.state.session.title == "first"
            assert response.state.event_id == first_cursor
            assert response.last_event_id == first_cursor


@pytest.mark.asyncio
async def test_a_read_answering_while_a_later_root_batch_is_processed_keeps_its_cursor(
    tmp_path: Path, model_gate: asyncio.Event, process_services: ProcessServices
) -> None:
    """*Prepare*: A subscribed adapter whose events are forwarded, with a
        rename the stream published.
    *Do*: Read while a second rename's batch is numbered but not yet done
        processing when the read answers.
    *Assert*: The read replies with the state of its bookmark and the cursor
        it covers, not the IDs the second rename's batch already numbered.
    """
    # Prepare
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        async with forwarding(harness):
            await _rename(harness, "first")
            await adapter.flush_events()
            first_cursor = adapter._event_id
            api_path = adapter._api_path
            assert api_path is not None
            paused = asyncio.Event()
            release = asyncio.Event()
            armed = False
            closing_events = api_path._closing_events

            async def pausing(*args: Any, **kwargs: Any) -> Any:
                if armed and not paused.is_set():
                    paused.set()
                    await release.wait()
                return await closing_events(*args, **kwargs)

            api_path._closing_events = pausing  # type: ignore[method-assign]
            read_page = api_path._read_page
            pages = 0

            async def advancing(*args: Any, **kwargs: Any) -> Any:
                nonlocal armed, pages
                page = await read_page(*args, **kwargs)
                pages += 1
                if pages == 1:
                    armed = True
                    await _rename(harness, "second")
                    await asyncio.wait_for(paused.wait(), 10)
                    release.set()
                return page

            api_path._read_page = advancing  # type: ignore[method-assign]

            # Do
            response = await adapter.read(
                SessionReadParams(session_id=adapter.session_id)
            )
            await adapter.flush_events()

            # Assert
            assert pages >= 1
            assert paused.is_set()
            assert adapter._event_id > first_cursor
            assert response.state.session.title == "first"
            assert response.state.event_id == first_cursor
            assert response.last_event_id == first_cursor


@pytest.mark.asyncio
async def test_a_read_followed_by_a_later_root_batch_covers_the_adapter_events_before_it(
    tmp_path: Path, model_gate: asyncio.Event, process_services: ProcessServices
) -> None:
    """*Prepare*: A subscribed adapter whose events are forwarded, with a
        rename the stream published, then a turn queue update of the
        adapter's own.
    *Do*: Read while a second rename is published once the first page holds
        its state and bookmark, before it returns.
    *Assert*: The read's cursor covers the adapter's own update, which its
        state shows, and not the second rename.
    """
    # Prepare
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        async with forwarding(harness):
            await _rename(harness, "first")
            await adapter.flush_events()
            first_cursor = adapter._event_id
            state = adapter._translated_state
            assert state is not None
            adapter.publish_turn_queue(state.turn_queue)
            await adapter.flush_host_events()
            own_cursor = adapter._event_id
            api_path = adapter._api_path
            assert api_path is not None
            read_page = api_path._read_page
            pages = 0

            async def advancing(*args: Any, **kwargs: Any) -> Any:
                nonlocal pages
                page = await read_page(*args, **kwargs)
                pages += 1
                if pages == 1:
                    await _rename(harness, "second")
                    await adapter.flush_events()
                return page

            api_path._read_page = advancing  # type: ignore[method-assign]

            # Do
            response = await adapter.read(
                SessionReadParams(session_id=adapter.session_id)
            )

            # Assert
            assert own_cursor > first_cursor
            assert adapter._event_id > own_cursor
            assert response.state.session.title == "first"
            assert response.state.event_id == own_cursor
            assert response.last_event_id == own_cursor


@pytest.mark.asyncio
async def test_a_read_keeps_the_cursor_of_its_bookmark_while_a_subscription_widens_history(
    tmp_path: Path, model_gate: asyncio.Event, process_services: ProcessServices
) -> None:
    """*Prepare*: A subscribed adapter whose events are forwarded, after one
        Turn and a rename the stream published.
    *Do*: Read while, before its first page returns, a second rename is
        published and a subscription widening the history installs a read.
    *Assert*: The read replies with the state of its first page and the cursor
        its bookmark is known by, not the current one.
    """
    # Prepare
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        async with forwarding(harness) as forwarded:
            await _answer_one_turn(adapter, forwarded)
            await _rename(harness, "first")
            await adapter.flush_events()
            first_cursor = adapter._event_id
            api_path = adapter._api_path
            assert api_path is not None
            installed = api_path._installed_read_seq
            read_page = api_path._read_page

            async def widening(*args: Any, **kwargs: Any) -> Any:
                api_path._read_page = read_page  # type: ignore[method-assign]
                page = await read_page(*args, **kwargs)
                await _rename(harness, "second")
                await adapter.flush_events()
                api_path._root_has_older = True
                subscription = await adapter.subscribe(
                    SessionReadParams(
                        session_id=adapter.session_id, history=PageRequest(limit=500)
                    )
                )
                await cast(Any, subscription.events).aclose()
                return page

            api_path._read_page = widening  # type: ignore[method-assign]

            # Do
            response = await adapter.read(
                SessionReadParams(session_id=adapter.session_id)
            )

            # Assert
            assert api_path._installed_read_seq > installed
            assert adapter._event_id > first_cursor
            assert response.state.session.title == "first"
            assert response.state.event_id == first_cursor
            assert response.last_event_id == first_cursor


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
async def test_auto_steer_into_waiting_turn_delivers_history_entry_before_queue_update(
    tmp_path: Path, model_gate: asyncio.Event, process_services: ProcessServices
) -> None:
    """*Prepare*: A subscribed adapter whose events are forwarded, with a running
        Turn and one queued prompt.
    *Do*: Report that the Turn's only running tool is ``self.wait`` so the prompt
        queue auto-steers the queued prompt into the Turn.
    *Assert*: Clients receive ``history/entryAdded`` (``source="turn_steer"``)
        strictly before the empty ``turn/queueUpdated``, never leaving a gap
        where the user's message is neither queued nor in history.
    """
    # Prepare
    model_gate.clear()
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        try:
            async with forwarding(harness) as forwarded:
                await adapter.flush_events()
                await _enqueue_behind_a_running_turn(harness, forwarded)
                await until(lambda: bool(_of_type(forwarded, TurnQueueUpdated)))
                await asyncio.wait_for(adapter.flush_events(), timeout=2)

                turn_id = adapter.queue_active_turn_id()
                assert turn_id is not None
                prompt_queue = adapter._prompt_queue
                assert prompt_queue is not None
                queued_entry_id = prompt_queue.state.public.items[0].entries[0].entry_id
                assert queued_entry_id is not None

                # Do: simulate the Turn entering `self.wait`.
                prompt_queue.entry_reported(
                    PublicEffectEntry(
                        id="wait-call-1",
                        session_id=adapter.session_id,
                        turn_id=turn_id,
                        created_at=0,
                        updated_at=0,
                        generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
                        title="self.wait",
                        detail=GenericEffectDetail(
                            tool_name="self.wait",
                            display=EffectCallDisplay(
                                summary="self.wait", status_text="self.wait"
                            ),
                        ),
                        state=RunningEffectState(),
                    )
                )
                await until(
                    lambda: any(
                        isinstance(e.event, TurnQueueUpdated)
                        and not e.event.queue.items
                        for e in forwarded
                    )
                )

                # Assert: steered history entry arrives strictly before empty queue update.
                steer_indices = [
                    idx
                    for idx, e in enumerate(forwarded)
                    if isinstance(e.event, HistoryEntryAdded)
                    and isinstance(e.event.entry, PublicMessageEntry)
                    and e.event.entry.id == queued_entry_id
                    and e.event.entry.source == "turn_steer"
                ]
                empty_queue_indices = [
                    idx
                    for idx, e in enumerate(forwarded)
                    if isinstance(e.event, TurnQueueUpdated) and not e.event.queue.items
                ]
                assert len(steer_indices) == 1
                assert len(empty_queue_indices) == 1
                assert steer_indices[0] < empty_queue_indices[0]
                steer_event_id = forwarded[steer_indices[0]].event_id
                queue_event_id = forwarded[empty_queue_indices[0]].event_id
                assert steer_event_id is not None
                assert queue_event_id is not None
                assert steer_event_id < queue_event_id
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
            assert adapter._api_path._hold is not None
            assert len(forwarded) == delivered_before_release
            second.after_response()
            await asyncio.wait_for(adapter.flush_events(), timeout=2)
            assert len(forwarded) > delivered_before_release


@pytest.mark.asyncio
@pytest.mark.parametrize("reattach", [False, True], ids=["attached", "reattached"])
async def test_only_the_running_checkpoint_escapes_a_mixed_compaction_batch(
    tmp_path: Path,
    model_gate: asyncio.Event,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
    reattach: bool,
) -> None:
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        async with AsyncExitStack() as stack:
            forwarded = await stack.enter_async_context(forwarding(harness))
            await _answer_one_turn(adapter, forwarded)
            params = SessionReadParams(session_id=adapter.session_id)
            before_history = (await adapter.read(params)).state.history or []
            narrow = params.model_copy(update={"history": PageRequest(limit=1)})
            await stack.aclose()
            sub = await adapter.subscribe(narrow)
            assert sub.snapshot.state.history == before_history[-1:]
            # An ordinary attach still projects only the requested page.
            assert adapter._translated_state == sub.snapshot.state
            forwarded = await stack.enter_async_context(
                forwarding(replace(harness, events=sub.events))
            )
            transport = api_transport(adapter)
            log = transport._log
            append = log.append
            before, _ = await transport.read_with_extensions(
                ApiSessionReadParams(session_id=adapter.session_id)
            )
            renamed = before.state.session.model_copy(update={"title": "held title"})

            async def with_notice(items: Sequence[StreamItem]) -> list[StreamEvent]:
                if not any(
                    isinstance(item, HistoryEntryAddedEvent)
                    and isinstance(item.entry, CheckpointHistoryEntry)
                    and item.entry.generation_status == "generating"
                    for item in items
                ):
                    return await append(items)
                # The compaction's own updates follow its start, in its batch and
                # in a separate one, which must also replay against the running
                # checkpoint.
                appended = await append([
                    *items,
                    VibeExtension(NOTICE, {"message": "held notice"}),
                ])
                await append([SessionUpdatedEvent(session=renamed)])
                return appended

            monkeypatch.setattr(log, "append", with_notice)
            model_gate.clear()
            compact = asyncio.create_task(
                adapter.compact(SessionCompactParams(session_id=adapter.session_id))
            )
            try:
                await until(lambda: bool(_of_type(forwarded, HistoryEntryAdded)))
                # What preceded the start went out before it, none of what is held.
                *earlier, start = forwarded
                assert isinstance(start.event, HistoryEntryAdded)
                assert not _of_type(earlier, HistoryEntryAdded)
                assert not _of_type(earlier, ServerWarning)
                assert all(
                    update.session.title != "held title"
                    for update in _of_type(earlier, SessionUpdated)
                )
                running = start.event.entry
                assert isinstance(running, PublicCheckpointEntry)
                # Make the reads reflect the rename already appended above.
                raw_read = transport.read_with_extensions

                async def read_with_rename(params: ApiSessionReadParams) -> Any:
                    result, extensions = await raw_read(params)
                    state = result.state.model_copy(update={"session": renamed})
                    return result.model_copy(update={"state": state}), extensions

                monkeypatch.setattr(transport, "read_with_extensions", read_with_rename)
                read = await adapter.read(params)
                assert read.state.history == [*before_history, running]
                assert read.state.session.title != "held title"
                assert read.last_event_id == start.event_id
                if reattach:
                    await stack.aclose()
                    subscription = await adapter.subscribe(narrow)
                    assert subscription.snapshot.state.history == [running]
                    assert subscription.snapshot.last_event_id == adapter._event_id
                    reread = await adapter.read(params)
                    assert reread.state.history == read.state.history
                    assert reread.last_event_id == subscription.snapshot.last_event_id
                    read = reread
                    forwarded = await stack.enter_async_context(
                        forwarding(replace(harness, events=subscription.events))
                    )
                before_release = list(forwarded)
                without_history = await adapter.read(
                    params.model_copy(update={"history": None})
                )
                assert without_history.state.history is None
                assert without_history.state.session == read.state.session
                assert without_history.last_event_id == read.last_event_id
            finally:
                model_gate.set()
                result = await compact
            try:
                # Even after terminal events have been numbered, no read
                # claims them until the reply is delivered.
                assert await adapter.read(params) == read
                assert forwarded == before_release
            finally:
                assert result.after_response is not None
                result.after_response()
            await adapter.flush_events()
            # Later runtime updates can supersede the rename; its notification
            # still goes out in order, but never before the reply.
            assert any(
                update.session.title == "held title"
                for update in _of_type(forwarded, SessionUpdated)
            )
            assert len(_of_type(forwarded, ServerWarning)) == 1
            assert _of_type(forwarded, HistoryEntryAdded) == (
                [] if reattach else [start.event]
            )
            (update,) = _of_type(forwarded, HistoryEntryUpdated)
            assert update.previous == running
            assert update.entry.id == running.id
            assert result.response.state.history == [*before_history, update.entry]


@pytest.mark.asyncio
async def test_compact_does_not_require_delivery_of_a_read_bookmark(
    tmp_path: Path,
    model_gate: asyncio.Event,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A target reader can replay past a dropped delta without ever seeing its ID."""
    async with (
        api_adapter(tmp_path, process_services=process_services) as harness,
        forwarding(harness) as forwarded,
    ):
        adapter = harness.adapter
        await _answer_one_turn(adapter, forwarded)
        transport = api_transport(adapter)
        read = transport.read_with_extensions

        async def with_dropped_cursor(params: ApiSessionReadParams) -> Any:
            state, ext = await read(params)
            # Neither the pre-dispatch nor the post-command tail is durable.
            bookmark = {"last_event_id": "dropped-delta"}
            return state.model_copy(update=bookmark), ext.model_copy(update=bookmark)

        monkeypatch.setattr(transport, "read_with_extensions", with_dropped_cursor)
        async with asyncio.timeout(2):
            result = await adapter.compact(
                SessionCompactParams(session_id=adapter.session_id)
            )
        assert result.after_response is not None
        result.after_response()
        assert isinstance(
            (result.response.state.history or [])[-1], PublicCheckpointEntry
        )


@pytest.mark.asyncio
async def test_compact_starts_after_a_buffered_old_checkpoint_and_answers_a_pending_read(
    tmp_path: Path,
    model_gate: asyncio.Event,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pump = _hold_stream_pump(monkeypatch)
    pump.set()
    async with (
        api_adapter(tmp_path, process_services=process_services) as harness,
        forwarding(harness) as forwarded,
    ):
        adapter = harness.adapter
        await _answer_one_turn(adapter, forwarded)
        path = adapter._api_path
        assert path is not None
        pump.clear()
        await path.commands.compact(None)
        old = (await _api_history(adapter))[-1]
        assert isinstance(old, CheckpointHistoryEntry)
        params = SessionReadParams(session_id=adapter.session_id)
        reading = asyncio.create_task(adapter.read(params))
        await until(lambda: bool(path._pending_reads))
        model_gate.clear()
        forwarded.clear()
        compact = asyncio.create_task(
            adapter.compact(SessionCompactParams(session_id=adapter.session_id))
        )
        try:
            await until(lambda: path._hold is not None)
            pump.set()
            await until(lambda: len(_of_type(forwarded, HistoryEntryAdded)) >= 2)
            # The old checkpoint precedes the start, so clients get it first.
            earlier, start = _of_type(forwarded, HistoryEntryAdded)
            assert earlier.entry.id == old.id
            assert start.entry.id != old.id
            # The read cannot wait for an old checkpoint behind the fence.
            read = await asyncio.wait_for(reading, timeout=2)
            assert old.id not in {entry.id for entry in read.state.history or []}
        finally:
            model_gate.set()
            pump.set()
            result = await compact
            assert result.after_response is not None
            result.after_response()
            await asyncio.gather(reading, return_exceptions=True)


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
                # The gate can also close while an open read awaits its next append.
                await pump_released.wait()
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


@pytest.mark.asyncio
async def test_compaction_keeps_older_pages_of_tool_history_readable(
    tmp_path: Path, model_gate: asyncio.Event, process_services: ProcessServices
) -> None:
    """A held page of 500 public tools spans 1,000 call and result entries."""
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        async with forwarding(harness) as events:
            await _answer_one_turn(adapter, events)
        before = await adapter.read(SessionReadParams(session_id=adapter.session_id))
        runtime = harness.runtime_session._runtime
        assert runtime is not None
        tool_ids = [f"effect-{i}" for i in range(600)]
        await runtime.append_public_history_entries([
            {
                "type": "effect",
                "id": tool_id,
                "generationStatus": "completed",
                "title": "example_tool",
                "state": {
                    "status": "completed",
                    "display": {"success": True, "message": "done"},
                },
            }
            for tool_id in tool_ids
        ])

        compact = await adapter.compact(
            SessionCompactParams(session_id=adapter.session_id)
        )
        try:
            latest = await adapter._history_list(
                SessionHistoryListParams(
                    session_id=adapter.session_id, page=PageRequest(limit=500)
                )
            )
            assert [entry.id for entry in latest.items] == tool_ids[100:]
            assert latest.next_cursor == tool_ids[100]
            older = await adapter._history_list(
                SessionHistoryListParams(
                    session_id=adapter.session_id,
                    page=PageRequest(limit=500, cursor=latest.next_cursor),
                )
            )
            assert [entry.id for entry in older.items] == [
                *(entry.id for entry in before.state.history or []),
                *tool_ids[:100],
            ]
            assert older.next_cursor is None
        finally:
            assert compact.after_response is not None
            compact.after_response()


@pytest.mark.asyncio
async def test_compaction_read_discovers_the_running_checkpoint_without_a_follower(
    tmp_path: Path, model_gate: asyncio.Event, process_services: ProcessServices
) -> None:
    """With no stream to publish the start, a read and page still see it exactly once."""
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        async with forwarding(harness) as events:
            await _answer_one_turn(adapter, events)
        assert not adapter._events_subscribed
        params = SessionReadParams(session_id=adapter.session_id)
        before = await adapter.read(params)
        model_gate.clear()
        compact = asyncio.create_task(
            adapter.compact(SessionCompactParams(session_id=adapter.session_id))
        )
        try:
            async with asyncio.timeout(3):
                while True:
                    read = await adapter.read(params)
                    checkpoints = [
                        entry
                        for entry in read.state.history or []
                        if isinstance(entry, PublicCheckpointEntry)
                        and entry.kind == "compaction"
                    ]
                    if checkpoints:
                        break
                    await asyncio.sleep(0.01)
            (running,) = checkpoints
            assert running.generation_status == "in_progress"
            assert read.last_event_id == read.state.event_id == before.last_event_id
            listed = await adapter._history_list(
                SessionHistoryListParams(session_id=adapter.session_id)
            )
            assert listed.items == [*(before.state.history or []), running]
            narrow = await adapter.read(
                params.model_copy(update={"history": PageRequest(limit=1)})
            )
            assert narrow.state.history == [running]
            assert narrow.state.history_before_cursor == running.id
            omitted = await adapter.read(params.model_copy(update={"history": None}))
            assert (
                omitted.state.history is None
                and omitted.state.history_before_cursor is None
            )
            assert omitted.state.session == narrow.state.session
        finally:
            model_gate.set()
            result = await compact
            assert result.after_response is not None
            result.after_response()
        assert result.response.state.history
        terminal = result.response.state.history[-1]
        assert terminal.id == running.id and terminal.generation_status == "completed"
