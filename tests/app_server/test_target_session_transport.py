"""The transport to a target Session, with the target runtime replaced."""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from typing import Any, cast

import pytest

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    BackgroundProcess,
    BackgroundProcessesUpdatedEvent,
    Event,
    MessageHistoryEntry,
    Page,
    PageRequest,
    Session,
    SessionState,
    TextContentBlock,
    TurnStartedEvent,
    TurnState,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    BackgroundProcessOutputChunk,
    BackgroundProcessStopResponse,
    EventsReadParams,
    SessionReadParams,
    SessionReadResponse,
    TurnStartParams,
    TurnStartResponse,
)
from mistralai_vibe_local_harness.session_protocol import BackgroundProcessOutputRead
from mistralai_vibe_local_harness.vibe import HarnessSessionError
from mistralai_vibe_local_harness.vibe._session_api_extensions import (
    BACKGROUND_PROCESSES_UPDATED,
    TURN_DETAILS,
    VibeExtensionEvent,
)

_transport = pytest.importorskip("vibe.app_server._target_session_transport")
_session = pytest.importorskip("vibe.app_server._target_runtime_session")
_observations = pytest.importorskip("vibe.app_server._target_observations")

SESSION_ID = "session-1"
ENTRY_ID = "entry-1"
TURN = TurnState(
    id="turn-1", status="running", started_at=1, history_entry_ids=[ENTRY_ID]
)


class _Dumped:
    """A target model as the transport reads it: through its JSON."""

    def __init__(self, model: Any) -> None:
        self._model = model

    def model_dump(self, **kwargs: Any) -> Any:
        return self._model.model_dump(**kwargs)


class _Attachment:
    async def request(self, method: str, params: object, result: object) -> _Dumped:
        return _Dumped(TurnStartResponse(turn=TURN, last_event_id="event-1"))


def _turn_started() -> Event:
    return Event(
        event_id="event-1",
        emitted_at=1,
        session_id=SESSION_ID,
        root_session_id=SESSION_ID,
        payload=TurnStartedEvent(turn=TURN),
    )


@pytest.mark.asyncio
async def test_a_queued_turn_names_its_queue_item_when_its_start_is_read_after_the_reply() -> (
    None
):
    # Prepare
    transport = _transport.TargetSessionApiTransport(
        cast(Any, _Attachment()), SESSION_ID, start=None
    )
    await transport.start_queued_turn(
        TurnStartParams(
            session_id=SESSION_ID,
            message_entry_id=ENTRY_ID,
            message=[TextContentBlock(text="hi")],
        ),
        entry_id=ENTRY_ID,
    )

    # Do
    batch = transport._batch([_turn_started()])

    # Assert
    [details] = [
        item
        for item in batch.events
        if isinstance(item, VibeExtensionEvent) and item.type == TURN_DETAILS
    ]
    assert details.data["queueItemId"] == ENTRY_ID
    assert details.data["turnId"] == TURN.id


def test_a_process_with_a_status_a_newer_runtime_added_is_left_out_of_the_list() -> (
    None
):
    """The Session API reads a status it does not know as ``UnknownValue``;
    the processes Vibe lists keep the statuses its clients know.
    """
    # Prepare
    transport = _transport.TargetSessionApiTransport(
        cast(Any, _Attachment()), SESSION_ID, start=None
    )
    processes = [
        BackgroundProcess.model_validate({
            "processId": process_id,
            "command": "npm run dev",
            "status": status,
            "startedAt": 1,
        })
        for process_id, status in (("known", "running"), ("newer", "paused"))
    ]
    event = Event(
        event_id="event-1",
        emitted_at=1,
        session_id=SESSION_ID,
        root_session_id=SESSION_ID,
        payload=BackgroundProcessesUpdatedEvent(processes=processes),
    )

    # Do
    batch = transport._batch([event])

    # Assert
    [updated] = [
        item
        for item in batch.events
        if isinstance(item, VibeExtensionEvent)
        and item.type == BACKGROUND_PROCESSES_UPDATED
    ]
    listed = cast(Any, updated.data)["processes"]
    assert [(p["processId"], p["status"]) for p in listed] == [("known", "running")]


class _StoppingTransport:
    session_id = SESSION_ID

    async def stop_background_process(
        self, process_id: str
    ) -> BackgroundProcessStopResponse:
        return BackgroundProcessStopResponse(
            process=BackgroundProcess.model_validate({
                "processId": process_id,
                "command": "npm run dev",
                "status": "killed_by_host",
                "startedAt": 1,
            }),
            last_event_id="event-1",
        )


@pytest.mark.asyncio
async def test_a_stopped_process_with_an_end_status_a_newer_runtime_added_reads_as_stopped() -> (
    None
):
    # Prepare
    session = _session.TargetRuntimeSession(
        cast(Any, _StoppingTransport()),
        cwd="/tmp",
        ephemeral=False,
        started_by_session_id=None,
        ended_left_turn=False,
        on_shutdown=lambda: None,
        derived=cast(Any, None),
        observations=_observations.TargetObservationQueue(),
    )

    # Do
    stopped = await session.stop_background_process("process-1")

    # Assert
    assert (stopped.process_id, stopped.status) == ("process-1", "stopped")


def _chunk(data: bytes, cursor: int, *, truncated_before: bool = False) -> Any:
    return BackgroundProcessOutputChunk(
        output_base64=base64.b64encode(data).decode("ascii"),
        cursor=str(cursor),
        truncated_before=truncated_before,
    )


def test_a_read_from_the_end_past_a_gap_reports_no_older_output_than_kept() -> None:
    """The stream skipped output the reader fell behind on: what it skipped is
    gone, so a page that starts at the oldest output kept has nothing older.
    """
    # Prepare
    output = _session._Output.first(_chunk(b"old", 3))

    # Do
    output.add(_chunk(b"new", 10, truncated_before=True), keep=None)
    page = output.page(
        BackgroundProcessOutputRead(
            process_id="process-1", from_end=True, cursor=0, wait_ms=0, max_bytes=3
        )
    )

    # Assert
    assert (page.output_start_cursor, page.next_cursor) == (7, 10)
    assert not page.has_more
    assert page.truncated_before


class _ReadAttachment:
    """A target Session that answers a read with the pages it is asked for."""

    def __init__(self) -> None:
        self.asked: list[Any] = []

    async def request(self, method: str, params: Any, result: object) -> _Dumped:
        self.asked.append(params)
        entry = MessageHistoryEntry(
            id=ENTRY_ID,
            role="user",
            content=[TextContentBlock(text="hi")],
            index=0,
            turn_id=TURN.id,
            generation_status="complete",
            created_at=1,
            updated_at=1,
        )
        state = SessionState(
            session=Session(
                id=SESSION_ID,
                root_session_id=SESSION_ID,
                status="waiting",
                created_at=1,
                updated_at=1,
            ),
            history=Page(
                items=[entry] * (params.history.limit if params.history else 3)
            ),
            turns=Page(items=[TURN] * (params.turns.limit if params.turns else 3)),
        )
        return _Dumped(SessionReadResponse(state=state, last_event_id="event-1"))


@pytest.mark.asyncio
async def test_a_read_without_pages_asks_the_target_for_one_entry_and_answers_none() -> (
    None
):
    """The target answers a missing page with every entry, the local runtime with none."""
    # Prepare
    attachment = _ReadAttachment()
    transport = _transport.TargetSessionApiTransport(
        cast(Any, attachment), SESSION_ID, start=None
    )

    # Do
    read, extensions = await transport.read_with_extensions(
        SessionReadParams(session_id=SESSION_ID)
    )

    # Assert
    [asked] = attachment.asked
    assert (asked.history.limit, asked.turns.limit) == (1, 1)
    assert (read.state.history, read.state.turns) == (None, None)
    assert extensions.last_event_id == "event-1"


@pytest.mark.asyncio
async def test_a_read_with_pages_gets_them() -> None:
    # Prepare
    attachment = _ReadAttachment()
    transport = _transport.TargetSessionApiTransport(
        cast(Any, attachment), SESSION_ID, start=None
    )

    # Do
    read, _ = await transport.read_with_extensions(
        SessionReadParams(
            session_id=SESSION_ID,
            history=PageRequest(limit=2),
            turns=PageRequest(limit=2),
        )
    )

    # Assert
    [asked] = attachment.asked
    assert (asked.history.limit, asked.turns.limit) == (2, 2)
    assert read.state.history is not None and len(read.state.history.items) == 2
    assert read.state.turns is not None and len(read.state.turns.items) == 2


class _TerminatedTransport:
    """A target Session closed while a client reads a process's output."""

    session_id = SESSION_ID

    async def read_background_process_output(
        self, process_id: str, *, after_cursor: str | None
    ) -> AsyncIterator[Any]:
        from mistralai.vibe.harness.app_server.session.transport import (
            SessionTerminatedError,
        )

        raise SessionTerminatedError("closed")
        yield


@pytest.mark.asyncio
async def test_an_output_read_of_a_session_closed_meanwhile_is_process_unavailable() -> (
    None
):
    """As on a local Session whose processes are no longer attached."""
    # Prepare
    session = _session.TargetRuntimeSession(
        cast(Any, _TerminatedTransport()),
        cwd="/tmp",
        ephemeral=False,
        started_by_session_id=None,
        ended_left_turn=False,
        on_shutdown=lambda: None,
        derived=cast(Any, None),
        observations=_observations.TargetObservationQueue(),
    )

    # Do
    with pytest.raises(HarnessSessionError) as raised:
        await session.read_background_process_output(
            BackgroundProcessOutputRead(
                process_id="process-1", from_end=True, cursor=0, wait_ms=0, max_bytes=10
            )
        )

    # Assert
    assert raised.value.code == "process_unavailable"
    assert raised.value.details == {"process_id": "process-1"}


def _started_at(event_id: str) -> Any:
    async def start() -> str:
        return event_id

    return start


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("start_event_id", "bookmark"),
    [("event-1", ""), ("event-0", "event-1")],
    ids=["no event since the start", "an event since the start"],
)
async def test_a_read_after_the_start_has_the_unstarted_bookmark_until_an_event_follows(
    start_event_id: str, bookmark: str
) -> None:
    """The stream follows from the start, so a command that adds no event leaves
    nothing to wait for.
    """
    # Prepare
    transport = _transport.TargetSessionApiTransport(
        cast(Any, _ReadAttachment()), SESSION_ID, start=_started_at(start_event_id)
    )
    await transport._ensure_started()

    # Do
    _, extensions = await transport.read_with_extensions(
        SessionReadParams(session_id=SESSION_ID)
    )

    # Assert
    assert extensions.last_event_id == bookmark


class _StreamAttachment:
    """A target Session whose stream records the bookmark it is opened at."""

    def __init__(self) -> None:
        self.after: list[str] = []

    async def read_events(self, params: Any) -> Any:
        self.after.append(params.after_event_id)
        return
        yield


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("session_id", "after", "asked"),
    [
        (SESSION_ID, "", "event-1"),
        (SESSION_ID, "event-2", "event-2"),
        ("child-1", "", ""),
    ],
    ids=["the unstarted bookmark", "a later bookmark", "a subagent's stream"],
)
async def test_a_stream_at_the_unstarted_bookmark_follows_from_the_start(
    session_id: str, after: str, asked: str
) -> None:
    # Prepare
    attachment = _StreamAttachment()
    transport = _transport.TargetSessionApiTransport(
        cast(Any, attachment), SESSION_ID, start=_started_at("event-1")
    )
    await transport._ensure_started()

    # Do
    _ = [
        item
        async for item in transport.read_events(
            EventsReadParams(session_id=session_id, after_event_id=after)
        )
    ]

    # Assert
    assert attachment.after == [asked]
