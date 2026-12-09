"""How a manual compaction's hold on the session-owned root stream meets subscribers,
outages, the Host's own writes and an abandoned reply.

The Session API pump holds the batches that follow a compaction's start until
the compact reply is out. These tests drive one adapter on the Session API path
and check what each subscriber and the reply see.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast
from unittest.mock import AsyncMock

import pytest

from mistralai_vibe_local_harness.protocol import (
    RustCompletionResult,
    RustCompletionSucceededEvent,
    RustTextContentBlock,
    RustTokenUsage,
)
from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    CheckpointHistoryEntry,
    HistoryEntryAddedEvent,
    SessionUpdatedEvent,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    SessionReadParams as ApiSessionReadParams,
)
from mistralai_vibe_local_harness.vibe import _local_actions
from mistralai_vibe_local_harness.vibe._session_api_events import SessionApiEventLog
from mistralai_vibe_local_harness.vibe._session_api_extensions import (
    NOTICE,
    StreamEvent,
    StreamItem,
    VibeExtension,
)
from tests.app_server._session_api_harness import (
    ApiAdapter,
    api_adapter,
    api_transport,
    until,
)
from vibe.app_server import _session_api_path
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._session_api_path import SessionApiPath
from vibe.app_server._session_api_streams import _StreamEnded
from vibe.app_server._session_backend_port import (
    SessionBackendEvent,
    SessionBackendResult,
)
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
    _HostShell,
)
from vibe.app_server.events import (
    HistoryEntryAdded,
    HistoryEntryUpdated,
    ServerWarning,
    SessionUpdated,
    TurnCompleted,
)
from vibe.app_server.models import (
    PublicCheckpointEntry,
    PublicSessionState,
    TextContentBlock,
)
from vibe.app_server.protocol import (
    SessionCompactParams,
    SessionCompactResponse,
    SessionReadParams,
    SessionTitleUpdateParams,
    TurnStartParams,
)

pytestmark = pytest.mark.asyncio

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


@dataclass
class _Followed:
    """What one subscription handed out, and the failure that ended it."""

    events: list[SessionBackendEvent] = field(default_factory=list)
    error: BaseException | None = None

    def of_type[EventT](self, event_type: type[EventT]) -> list[EventT]:
        return [e.event for e in self.events if isinstance(e.event, event_type)]

    @property
    def event_ids(self) -> list[int]:
        return [
            e.event_id
            for e in self.events
            if e.event_id is not None and not e.child_session
        ]

    def checkpoint_updates(self) -> list[HistoryEntryAdded | HistoryEntryUpdated]:
        return [event for _, event in self.checkpoint_updates_with_ids()]

    def checkpoint_updates_with_ids(
        self,
    ) -> list[tuple[int | None, HistoryEntryAdded | HistoryEntryUpdated]]:
        return [
            (e.event_id, e.event)
            for e in self.events
            if isinstance(e.event, HistoryEntryAdded | HistoryEntryUpdated)
            and isinstance(e.event.entry, PublicCheckpointEntry)
            and e.event.entry.kind == "compaction"
        ]


@asynccontextmanager
async def _following(
    path: SessionApiPath, events: AsyncIterator[SessionBackendEvent]
) -> AsyncIterator[_Followed]:
    """Consume a subscription in the background, as the app server's forwarder
    does, until the test is done or the stream fails it.
    """
    followed = _Followed()

    async def follow() -> None:
        try:
            async for event in events:
                followed.events.append(event)
        except Exception as exc:
            followed.error = exc

    task = asyncio.create_task(follow())
    try:
        # Handed out once it is no longer the pending subscription.
        await until(lambda: path._pending_subscriber is None)
        yield followed
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


def _api_path(adapter: UnifiedHarnessBackendAdapter) -> SessionApiPath:
    path = adapter._api_path
    assert path is not None
    return path


async def _answer_one_turn(harness: ApiAdapter, followed: _Followed) -> None:
    """Run one Turn to its end, so the Session has a Runtime that can compact."""
    adapter = harness.adapter
    await adapter.start_turn(
        TurnStartParams(
            session_id=adapter.session_id, message=[TextContentBlock(text="Hi")]
        )
    )
    await until(lambda: bool(followed.of_type(TurnCompleted)))
    await adapter.flush_events()


async def _rename(harness: ApiAdapter, title: str) -> None:
    await harness.host.rename(
        SessionTitleUpdateParams(session_id=harness.adapter.session_id, title=title)
    )


def _compact_params(adapter: UnifiedHarnessBackendAdapter) -> SessionCompactParams:
    return SessionCompactParams(session_id=adapter.session_id)


def _checkpoints(state: PublicSessionState) -> list[PublicCheckpointEntry]:
    return [
        entry
        for entry in state.history or []
        if isinstance(entry, PublicCheckpointEntry) and entry.kind == "compaction"
    ]


def _starts_compaction(items: Sequence[StreamItem]) -> bool:
    return any(
        isinstance(item, HistoryEntryAddedEvent)
        and isinstance(item.entry, CheckpointHistoryEntry)
        and item.entry.generation_status == "generating"
        for item in items
    )


def _watch_waits(
    event: asyncio.Event, monkeypatch: pytest.MonkeyPatch
) -> asyncio.Event:
    """Set the returned event once something waits on ``event``."""
    waiting = asyncio.Event()
    wait = event.wait

    async def watched() -> Literal[True]:
        waiting.set()
        return await wait()

    monkeypatch.setattr(event, "wait", watched)
    return waiting


async def _first_done(task: asyncio.Task[Any], event: asyncio.Event) -> None:
    """Return once ``task`` is done or ``event`` is set, whichever comes first."""
    waiter = asyncio.create_task(event.wait())
    try:
        async with asyncio.timeout(5):
            await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        waiter.cancel()


def _assert_numbered_from(followed: _Followed, last_event_id: int) -> None:
    """The subscription's numbered events follow its snapshot, none skipped."""
    ids = followed.event_ids
    assert ids == list(range(last_event_id + 1, last_event_id + 1 + len(ids)))


def _keep_the_stream_down(
    path: SessionApiPath, monkeypatch: pytest.MonkeyPatch
) -> asyncio.Event:
    """The pump reopens a lost stream only once the returned event is set."""
    allowed = asyncio.Event()
    recover = path._recover_after_backoff

    async def held(delay: float, *, immediate: bool) -> float:
        del immediate
        await allowed.wait()
        return await recover(delay, immediate=True)

    monkeypatch.setattr(path, "_recover_after_backoff", held)
    return allowed


async def _lose_the_stream(path: SessionApiPath) -> None:
    streams = path._streams
    assert streams is not None
    streams._queue.put_nowait(
        _StreamEnded(path._adapter.session_id, ConnectionError("stream lost"))
    )
    await until(lambda: path._streams is None)


def _hold_stream_reads(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """Hold every Session API stream before it hands out a batch, until the
    returned event is set.
    """
    released = asyncio.Event()
    follow_appends = SessionApiEventLog.follow_appends

    async def held_follow_appends(
        log: SessionApiEventLog, after_event_id: str | None
    ) -> AsyncIterator[Any]:
        stream = cast(AsyncGenerator[Any], follow_appends(log, after_event_id))
        try:
            while True:
                await released.wait()
                try:
                    batch = await anext(stream)
                except StopAsyncIteration:
                    return
                await released.wait()
                yield batch
        finally:
            await stream.aclose()

    monkeypatch.setattr(SessionApiEventLog, "follow_appends", held_follow_appends)
    return released


def _compaction_appends(
    harness: ApiAdapter,
    monkeypatch: pytest.MonkeyPatch,
    *,
    before: Sequence[StreamItem] = (),
    after: Sequence[StreamItem] = (),
    separately: Sequence[StreamItem] = (),
) -> None:
    """Add ``before`` and ``after`` to the batch that starts the compaction, and
    append ``separately`` as a batch of its own right after it.
    """
    log = api_transport(harness.adapter)._log
    append = log.append

    async def with_items(items: Sequence[StreamItem]) -> list[StreamEvent]:
        if not _starts_compaction(items):
            return await append(items)
        appended = await append([*before, *items, *after])
        if separately:
            await append(separately)
        return appended

    monkeypatch.setattr(log, "append", with_items)


async def _renamed_session(harness: ApiAdapter, title: str) -> SessionUpdatedEvent:
    """A Session update that renames the Session, as the Runtime would commit it."""
    read, _ = await api_transport(harness.adapter).read_with_extensions(
        ApiSessionReadParams(session_id=harness.adapter.session_id)
    )
    return SessionUpdatedEvent(
        session=read.state.session.model_copy(update={"title": title})
    )


def _completed(
    result: SessionBackendResult[SessionCompactResponse],
) -> PublicCheckpointEntry:
    (checkpoint,) = _checkpoints(result.response.state)
    assert checkpoint.generation_status == "completed"
    return checkpoint


@pytest.mark.parametrize("announced", [True, False], ids=["announced", "seeded"])
async def test_a_subscriber_attaching_while_a_compaction_runs_gets_its_start_once(
    tmp_path: Path,
    model_gate: asyncio.Event,
    process_services: ProcessServices,
    announced: bool,
) -> None:
    """*Prepare*: One answered Turn, then a compaction whose summary waits. Its
        start went out to the subscriber of the time (announced), or to nobody
        (seeded); that subscriber has gone.
    *Do*: Subscribe while the compaction runs, then let it end.
    *Assert*: The subscription is answered while the compaction still runs.
        Its snapshot holds the running checkpoint, and its stream completes it
        after the reply: no second start, no event ID skipped or repeated.
    """
    async with (
        api_adapter(tmp_path, process_services=process_services) as harness,
        AsyncExitStack() as stack,
    ):
        adapter = harness.adapter
        path = _api_path(adapter)
        first = await stack.enter_async_context(_following(path, harness.events))
        await _answer_one_turn(harness, first)
        if not announced:
            await stack.aclose()
            await until(lambda: not adapter._events_subscribed)
        model_gate.clear()
        compact = asyncio.create_task(adapter.compact(_compact_params(adapter)))
        try:
            if announced:
                await until(lambda: bool(first.checkpoint_updates()))
                await stack.aclose()
            else:
                await until(
                    lambda: path._hold is not None and path._hold.seeded is not None
                )
            async with asyncio.timeout(5):
                subscription = await adapter.subscribe(
                    SessionReadParams(session_id=adapter.session_id)
                )
            (running,) = _checkpoints(subscription.snapshot.state)
            assert running.generation_status == "in_progress"
            assert subscription.snapshot.last_event_id == adapter._event_id
            later = await stack.enter_async_context(
                _following(path, subscription.events)
            )
        finally:
            model_gate.set()
            result = await compact
        assert result.after_response is not None
        result.after_response()
        await adapter.flush_events()

        ((update_id, update),) = later.checkpoint_updates_with_ids()
        assert isinstance(update, HistoryEntryUpdated)
        assert update.previous == running
        assert update.entry == _completed(result)
        assert update.entry.id == running.id
        _assert_numbered_from(later, subscription.snapshot.last_event_id)
        # The reply carries the state the held updates lead to.
        assert update_id is not None
        assert update_id <= result.response.state.event_id


async def test_a_read_after_a_subscriber_left_a_running_compaction_shows_its_start_once(
    tmp_path: Path, model_gate: asyncio.Event, process_services: ProcessServices
) -> None:
    """*Prepare*: One answered Turn, then a compaction whose start nobody
        followed. A subscriber attaches while it runs, and leaves.
    *Do*: Read the Session.
    *Assert*: The read shows the running checkpoint the subscriber was shown,
        once.
    """
    async with (
        api_adapter(tmp_path, process_services=process_services) as harness,
        AsyncExitStack() as stack,
    ):
        adapter = harness.adapter
        path = _api_path(adapter)
        first = await stack.enter_async_context(_following(path, harness.events))
        await _answer_one_turn(harness, first)
        await stack.aclose()
        await until(lambda: not adapter._events_subscribed)
        params = SessionReadParams(session_id=adapter.session_id)
        model_gate.clear()
        compact = asyncio.create_task(adapter.compact(_compact_params(adapter)))
        try:
            await until(
                lambda: path._hold is not None and path._hold.seeded is not None
            )
            async with asyncio.timeout(5):
                subscription = await adapter.subscribe(params)
            (shown,) = _checkpoints(subscription.snapshot.state)
            await stack.enter_async_context(_following(path, subscription.events))
            await stack.aclose()
            await until(lambda: not adapter._events_subscribed)

            read = await adapter.read(params)
        finally:
            model_gate.set()
            result = await compact
        assert result.after_response is not None
        result.after_response()

    assert _checkpoints(read.state) == [shown]
    assert shown.generation_status == "in_progress"
    assert _completed(result).id == shown.id


@pytest.mark.parametrize("prepared", ["before", "during"])
async def test_a_subscriber_attaching_behind_a_prepared_compact_reply_gets_each_update_once(
    tmp_path: Path,
    model_gate: asyncio.Event,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
    prepared: str,
) -> None:
    """*Prepare*: One answered Turn and a compaction whose reply is prepared:
        its updates are numbered, and wait for the reply to be sent. A second
        subscription is asked for after that (before), or was on its way when
        the reply got prepared (during).
    *Do*: Send the reply.
    *Assert*: The subscription waits for the prepared updates to go out. Its
        snapshot then covers them, and its stream starts after them.
    """
    async with (
        api_adapter(tmp_path, process_services=process_services) as harness,
        AsyncExitStack() as stack,
    ):
        adapter = harness.adapter
        path = _api_path(adapter)
        first = await stack.enter_async_context(_following(path, harness.events))
        await _answer_one_turn(harness, first)
        params = SessionReadParams(session_id=adapter.session_id)
        if prepared == "before":
            result = await adapter.compact(_compact_params(adapter))
            hold = path._unsent
            assert hold is not None
            waiting = _watch_waits(hold.delivered, monkeypatch)
            subscribing = asyncio.create_task(adapter.subscribe(params))
        else:
            # Past its first look for prepared updates, the subscription waits.
            entered, resume = asyncio.Event(), asyncio.Event()
            start_gate = path._start_gate

            async def paused_start_gate() -> None:
                entered.set()
                await resume.wait()
                await start_gate()

            monkeypatch.setattr(path, "_start_gate", paused_start_gate)
            model_gate.clear()
            compact = asyncio.create_task(adapter.compact(_compact_params(adapter)))
            await until(lambda: bool(first.checkpoint_updates()))
            subscribing = asyncio.create_task(adapter.subscribe(params))
            async with asyncio.timeout(5):
                await entered.wait()
            model_gate.set()
            result = await compact
            hold = path._unsent
            assert hold is not None
            waiting = _watch_waits(hold.delivered, monkeypatch)
            resume.set()
        await _first_done(subscribing, waiting)
        assert not subscribing.done()
        sent_before = len(first.events)

        assert result.after_response is not None
        result.after_response()
        async with asyncio.timeout(5):
            subscription = await subscribing
        later = await stack.enter_async_context(_following(path, subscription.events))
        await _rename(harness, "After the compaction")
        await until(lambda: bool(later.of_type(SessionUpdated)))

        assert len(first.events) > sent_before
        checkpoint = _completed(result)
        assert _checkpoints(subscription.snapshot.state) == [checkpoint]
        assert subscription.snapshot.last_event_id >= result.response.state.event_id
        assert not later.checkpoint_updates()
        _assert_numbered_from(later, subscription.snapshot.last_event_id)


async def test_a_compact_reply_waiting_for_its_updates_is_sent_once_the_stream_is_lost(
    tmp_path: Path,
    model_gate: asyncio.Event,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: One answered Turn, and a compaction whose reply waits for the
        stream to bring its last update, which the stream holds back.
    *Do*: Lose the stream, and keep it down.
    *Assert*: The reply is sent anyway, from a read of the completed compaction.
    """
    stream_reads = _hold_stream_reads(monkeypatch)
    stream_reads.set()
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        path = _api_path(adapter)
        async with _following(path, harness.events) as followed:
            await _answer_one_turn(harness, followed)
            _keep_the_stream_down(path, monkeypatch)
            model_gate.clear()
            compact = asyncio.create_task(adapter.compact(_compact_params(adapter)))
            try:
                await until(lambda: bool(followed.checkpoint_updates()))
                hold = path._hold
                assert hold is not None
                reply_waits = _watch_waits(hold.ready, monkeypatch)
                stream_reads.clear()
                model_gate.set()
                async with asyncio.timeout(5):
                    await reply_waits.wait()

                await _lose_the_stream(path)
                async with asyncio.timeout(5):
                    result = await compact
            finally:
                model_gate.set()
                stream_reads.set()
                if not compact.done():
                    compact.cancel()
                await asyncio.gather(compact, return_exceptions=True)
            assert result.after_response is not None
            result.after_response()

        assert isinstance(followed.error, ConnectionError)
        (running,) = [
            update.entry
            for update in followed.checkpoint_updates()
            if isinstance(update, HistoryEntryAdded)
        ]
        assert _completed(result).id == running.id


async def test_a_compact_reply_does_not_wait_for_updates_a_reopened_stream_starts_after(
    tmp_path: Path,
    model_gate: asyncio.Event,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: One answered Turn whose stream was lost. A compaction runs to
        its end while the stream is down; its reply has not been sent yet.
    *Do*: Subscribe, which opens a new stream from a read past the compaction,
        then let the reply go.
    *Assert*: The reply is sent with the completed compaction, which the
        subscription's snapshot holds too; the subscription gets no update of
        it, and its later events follow its snapshot.
    """
    async with (
        api_adapter(tmp_path, process_services=process_services) as harness,
        AsyncExitStack() as stack,
    ):
        adapter = harness.adapter
        path = _api_path(adapter)
        first = await stack.enter_async_context(_following(path, harness.events))
        await _answer_one_turn(harness, first)
        reopen = _keep_the_stream_down(path, monkeypatch)
        await _lose_the_stream(path)
        committed, reply = asyncio.Event(), asyncio.Event()
        compact_command = path.commands.compact

        async def compact_then_wait(instructions: str | None) -> Any:
            compacted = await compact_command(instructions)
            committed.set()
            await reply.wait()
            return compacted

        monkeypatch.setattr(path.commands, "compact", compact_then_wait)
        compact = asyncio.create_task(adapter.compact(_compact_params(adapter)))
        try:
            async with asyncio.timeout(5):
                await committed.wait()
                subscription = await adapter.subscribe(
                    SessionReadParams(session_id=adapter.session_id)
                )
            later = await stack.enter_async_context(
                _following(path, subscription.events)
            )
            reopen.set()
            reply.set()
            async with asyncio.timeout(5):
                result = await compact
        finally:
            reopen.set()
            reply.set()
            if not compact.done():
                compact.cancel()
            await asyncio.gather(compact, return_exceptions=True)
        assert result.after_response is not None
        result.after_response()
        await _rename(harness, "After the compaction")
        await until(lambda: bool(later.of_type(SessionUpdated)))

        assert _checkpoints(subscription.snapshot.state) == [_completed(result)]
        assert not later.checkpoint_updates()
        _assert_numbered_from(later, subscription.snapshot.last_event_id)


async def test_an_abandoned_compact_reply_lets_the_updates_held_for_it_out_at_once(
    tmp_path: Path,
    model_gate: asyncio.Event,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: One answered Turn, and a compaction whose summary waits. The
        stream brought a notice and a rename after its start, which the
        compaction holds for its reply.
    *Do*: Abandon the reply, as a client that disconnects does.
    *Assert*: The notice and the rename go out while the compaction still
        runs; its end follows them once the summary is done.
    """
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        path = _api_path(adapter)
        async with _following(path, harness.events) as followed:
            await _answer_one_turn(harness, followed)
            renamed = await _renamed_session(harness, "held title")
            _compaction_appends(
                harness,
                monkeypatch,
                after=[VibeExtension(NOTICE, {"message": "held notice"})],
                separately=[renamed],
            )
            held_rename = asyncio.Event()
            compaction_start = path._compaction_start

            def watch(hold: Any, batch: Any) -> Any:
                if any(
                    getattr(item, "payload", None) == renamed
                    for item in batch.batch.events
                ):
                    held_rename.set()
                return compaction_start(hold, batch)

            monkeypatch.setattr(path, "_compaction_start", watch)
            model_gate.clear()
            compact = asyncio.create_task(adapter.compact(_compact_params(adapter)))
            try:
                async with asyncio.timeout(5):
                    await held_rename.wait()
                assert all(
                    update.session.title != "held title"
                    for update in followed.of_type(SessionUpdated)
                )

                await adapter.abandon_compaction_reply()
                await until(
                    lambda: any(
                        update.session.title == "held title"
                        for update in followed.of_type(SessionUpdated)
                    )
                )
                assert [
                    warning.params.warning.message
                    for warning in followed.of_type(ServerWarning)
                ] == ["held notice"]
                (start,) = followed.checkpoint_updates()
                assert isinstance(start, HistoryEntryAdded)
            finally:
                model_gate.set()
                result = await compact
            assert result.after_response is not None
            result.after_response()
            await until(lambda: len(followed.checkpoint_updates()) == 2)

        _, end = followed.checkpoint_updates()
        assert isinstance(end, HistoryEntryUpdated)
        assert end.entry == _completed(result)
        _assert_numbered_from(followed, harness.subscription.snapshot.last_event_id)


async def test_a_host_notice_made_while_what_preceded_a_compaction_start_translates_follows_it(
    tmp_path: Path,
    model_gate: asyncio.Event,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: One answered Turn, and a compaction whose start shares its
        batch with a rename the Session committed just before it. The Host
        makes a notice while the pump numbers that rename's update.
    *Do*: Compact.
    *Assert*: The subscriber gets the rename, then the notice, then the start:
        the order they were numbered in.
    """
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        path = _api_path(adapter)
        async with _following(path, harness.events) as followed:
            await _answer_one_turn(harness, followed)
            renamed = await _renamed_session(harness, "renamed before compaction")
            _compaction_appends(harness, monkeypatch, before=[renamed])
            # The subscription's merge idles once it handed out what it may.
            idle = asyncio.Event()
            either = _session_api_path._either

            async def watched_either(
                first: asyncio.Event, second: asyncio.Event
            ) -> None:
                idle.set()
                await either(first, second)

            monkeypatch.setattr(_session_api_path, "_either", watched_either)
            closing_events = path._closing_events

            async def notice_mid_batch(
                streams: Any, session_batch: Any, signals: Any
            ) -> list[SessionBackendEvent]:
                if any(
                    getattr(item, "payload", None) == renamed
                    for item in session_batch.batch.events
                ):
                    # The rename's update is numbered, not handed out yet.
                    idle.clear()
                    adapter._publish_notice("notice while translating")
                    async with asyncio.timeout(5):
                        await idle.wait()
                return await closing_events(streams, session_batch, signals)

            monkeypatch.setattr(path, "_closing_events", notice_mid_batch)
            result = await adapter.compact(_compact_params(adapter))
            assert result.after_response is not None
            result.after_response()
            await until(lambda: len(followed.checkpoint_updates()) == 2)

        order: list[str] = []
        for backend_event in followed.events:
            match backend_event.event:
                case SessionUpdated(session=session) if (
                    session.title == "renamed before compaction"
                ) and "rename" not in order:
                    order.append("rename")
                case ServerWarning(params=params) if (
                    params.warning.message == "notice while translating"
                ):
                    order.append("notice")
                case HistoryEntryAdded(entry=PublicCheckpointEntry(kind="compaction")):
                    order.append("start")
                case _:
                    pass
        assert order == ["rename", "notice", "start"]
        _assert_numbered_from(followed, harness.subscription.snapshot.last_event_id)


async def test_a_compaction_nobody_follows_publishes_what_it_held_after_its_reply(
    tmp_path: Path, model_gate: asyncio.Event, process_services: ProcessServices
) -> None:
    """*Prepare*: One answered Turn, and no subscription.
    *Do*: Compact, send the reply, then subscribe.
    *Assert*: The reply is read from the Session. The subscription is answered
        with the completed compaction, which the pump held for the reply and
        applied after it, and its stream goes on from its snapshot.
    """
    async with (
        api_adapter(tmp_path, process_services=process_services) as harness,
        AsyncExitStack() as stack,
    ):
        adapter = harness.adapter
        path = _api_path(adapter)
        first = await stack.enter_async_context(_following(path, harness.events))
        await _answer_one_turn(harness, first)
        await stack.aclose()
        await until(lambda: not adapter._events_subscribed)

        result = await adapter.compact(_compact_params(adapter))
        assert result.after_response is not None
        result.after_response()
        async with asyncio.timeout(5):
            subscription = await adapter.subscribe(
                SessionReadParams(session_id=adapter.session_id)
            )
        later = await stack.enter_async_context(_following(path, subscription.events))
        await _rename(harness, "After the compaction")
        await until(
            lambda: any(
                update.session.title == "After the compaction"
                for update in later.of_type(SessionUpdated)
            )
        )

        assert not result.events_flushed
        assert _checkpoints(subscription.snapshot.state) == [_completed(result)]
        assert not later.checkpoint_updates()
        _assert_numbered_from(later, subscription.snapshot.last_event_id)


async def test_what_a_refused_compaction_held_goes_out_before_the_next_one_starts(
    tmp_path: Path,
    model_gate: asyncio.Event,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: One answered Turn. A first compaction holds a rename the
        Session committed, and is refused. A second compaction is asked for
        before the pump took the first one's release, and has not started yet.
    *Do*: Let the pump take the release.
    *Assert*: The rename goes out at once, under the second compaction's hold.
        The second compaction then starts and ends after it.
    """
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        path = _api_path(adapter)
        async with _following(path, harness.events) as followed:
            await _answer_one_turn(harness, followed)
            renamed = await _renamed_session(harness, "held title")
            first_entered, refuse = asyncio.Event(), asyncio.Event()
            second_entered, second_starts = asyncio.Event(), asyncio.Event()
            compact_command = path.commands.compact
            calls = 0

            async def refused_then_held(instructions: str | None) -> Any:
                nonlocal calls
                calls += 1
                if calls == 1:
                    first_entered.set()
                    await refuse.wait()
                    raise ValueError("compaction refused")
                second_entered.set()
                await second_starts.wait()
                return await compact_command(instructions)

            monkeypatch.setattr(path.commands, "compact", refused_then_held)
            held_rename = asyncio.Event()
            compaction_start = path._compaction_start

            def watch(hold: Any, batch: Any) -> Any:
                if any(
                    getattr(item, "payload", None) == renamed
                    for item in batch.batch.events
                ):
                    held_rename.set()
                return compaction_start(hold, batch)

            monkeypatch.setattr(path, "_compaction_start", watch)
            # The pump stops at the first compaction's release until let go.
            at_release, take_release = asyncio.Event(), asyncio.Event()
            dispatch = path._dispatch_batch

            async def held_release(streams: Any, session_batch: Any, held: Any) -> None:
                if any(
                    getattr(item, "type", None)
                    == _session_api_path._COMPACTION_RELEASED
                    for item in session_batch.batch.events
                ):
                    at_release.set()
                    await take_release.wait()
                await dispatch(streams, session_batch, held)

            monkeypatch.setattr(path, "_dispatch_batch", held_release)
            params = _compact_params(adapter)
            async with asyncio.timeout(5):
                first = asyncio.create_task(adapter.compact(params))
                await first_entered.wait()
                await api_transport(adapter)._log.append([renamed])
                await held_rename.wait()
                refuse.set()
                with pytest.raises(Exception, match="compaction refused"):
                    await first
                await at_release.wait()
                second = asyncio.create_task(adapter.compact(params))
                await second_entered.wait()
            try:
                assert path._hold is not None
                take_release.set()
                await until(
                    lambda: any(
                        update.session.title == "held title"
                        for update in followed.of_type(SessionUpdated)
                    )
                )
                assert not followed.checkpoint_updates()
            finally:
                take_release.set()
                second_starts.set()
                result = await second
            assert result.after_response is not None
            result.after_response()
            await until(lambda: len(followed.checkpoint_updates()) == 2)

        start, end = followed.checkpoint_updates()
        assert isinstance(start, HistoryEntryAdded)
        assert isinstance(end, HistoryEntryUpdated)
        assert end.entry == _completed(result)
        _assert_numbered_from(followed, harness.subscription.snapshot.last_event_id)


async def test_a_flush_waits_for_the_host_events_numbered_before_it() -> None:
    """*Prepare*: A Host event numbered at event ID 5 is queued, and a flush
        at that point waits behind it.
    *Do*: Merge the subscriber's queue with the Host's.
    *Assert*: The Host event goes out before the flush is done, so a reply
        sent after the flush never overtakes it.
    """
    host = _HostShell(controller=cast(Any, None))
    path = SessionApiPath.__new__(SessionApiPath)
    path._adapter = cast(
        Any, SimpleNamespace(_host_shell=host, _settle_host_event=AsyncMock())
    )
    subscriber = _session_api_path._SubscriberQueue()
    subscriber.pending = False
    notice = SessionBackendEvent(event=cast(Any, object()))
    host.put(notice, last_event_id=5)
    flush = asyncio.create_task(subscriber.flush((5, 2)))
    await asyncio.sleep(0)
    merged = cast(AsyncGenerator[SessionBackendEvent], path._merged_events(subscriber))

    first = await anext(merged)

    assert first is notice
    assert not flush.done() and not any(b.is_set() for b in subscriber._barriers)
    following = asyncio.ensure_future(anext(merged))
    async with asyncio.timeout(1):
        await flush
    following.cancel()
    with suppress(asyncio.CancelledError):
        await following
    await merged.aclose()
