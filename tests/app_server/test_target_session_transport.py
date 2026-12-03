"""The transport to a target Session, with the target runtime replaced."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from types import SimpleNamespace
from typing import Any, cast

from pydantic import JsonValue
import pytest

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    AgentConfig,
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
    ConfigReadResponse,
    ConfigWriteResponse,
    EventsReadParams,
    SessionReadParams,
    SessionReadResponse,
    TurnStartParams,
    TurnStartResponse,
)
from mistralai_vibe_local_harness.session_protocol import BackgroundProcessOutputRead
from mistralai_vibe_local_harness.vibe import HarnessSessionError
from mistralai_vibe_local_harness.vibe._runtime_config import LocalModelRoute
from mistralai_vibe_local_harness.vibe._session_api_extensions import (
    BACKGROUND_PROCESSES_UPDATED,
    TURN_DETAILS,
    VibeExtensionEvent,
)
from vibe.app_server._config_writer import SessionConfigWriter
from vibe.app_server._session_api_commands import SessionApiCommands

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


@pytest.mark.asyncio
async def test_a_turn_start_waits_for_an_idle_write_and_the_next_write_waits_for_the_turn() -> (
    None
):
    """A model write lands before a Turn starts or waits for its end: the target
    would switch a running Turn's later model calls.
    """
    # Prepare
    transport = _transport.TargetSessionApiTransport(
        cast(Any, _Attachment()), SESSION_ID, start=None
    )
    params = TurnStartParams(
        session_id=SESSION_ID, message=[TextContentBlock(text="hi")]
    )

    # Do
    async with transport.idle_admission():
        start = asyncio.create_task(
            transport.request(
                "app_server/session/turn/start", params, TurnStartResponse
            )
        )
        for _ in range(5):
            await asyncio.sleep(0)
        held_back = not start.done()
    await start
    with pytest.raises(_transport.SessionTurnActiveError) as refused:
        async with transport.idle_admission():
            pass

    # Assert
    assert held_back
    assert refused.value.active_turn_id == TURN.id


_store = pytest.importorskip("vibe.app_server._target_session_store")
_target_config = pytest.importorskip("mistralai.vibe.harness.runtime.completion.config")
_SETTINGS = ("reasoning_effort", "thinking", "temperature", "top_p")


@pytest.mark.parametrize(
    "completion_type", ["anthropic", "mistral", "openai", "openai_responses"]
)
def test_each_completion_type_gets_the_model_settings_its_config_takes(
    completion_type: str,
) -> None:
    """A key its config lacks would refuse the start; one it has must be sent."""
    # Prepare
    # A model the Responses API takes sampling settings for.
    route = LocalModelRoute(model="gpt-4o", temperature=0.5, thinking="high", top_p=0.9)

    # Do
    fields = _store._route_fields(route, completion_type)
    parsed = _target_config.parse_completion_config({
        "type": completion_type,
        "base_url": "https://provider.example",
        "api_key_env_var": "PROVIDER_API_KEY",
        **fields,
    })

    # Assert
    assert set(fields) - {"model"} == {
        key for key in _SETTINGS if key in type(parsed).model_fields
    }


def test_a_model_write_clears_the_threshold_its_model_does_not_know() -> None:
    """The previous model's threshold must not stay, as the start leaves it unset."""
    # Do
    update = _store._ModelFields(
        completion={"model": "m"},
        compaction_completion={"model": "m"},
        auto_compact_threshold=None,
    ).update()

    # Assert
    assert "auto_compact_threshold" in update
    assert update["auto_compact_threshold"] is None


@pytest.mark.asyncio
async def test_a_start_cancelled_once_the_target_holds_the_session_runs_once() -> None:
    """The start records the Session as soon as the target holds it: a later
    command does not start it again.
    """
    # Prepare
    starts: list[str] = []
    transport: Any = None

    async def start() -> str:
        starts.append("start")
        transport.mark_started("event-1")
        raise asyncio.CancelledError

    transport = _transport.TargetSessionApiTransport(
        cast(Any, _Attachment()), SESSION_ID, start=start
    )
    params = TurnStartParams(
        session_id=SESSION_ID, message=[TextContentBlock(text="hi")]
    )

    # Do
    with pytest.raises(asyncio.CancelledError):
        await transport.request(
            "app_server/session/turn/start", params, TurnStartResponse
        )
    started = await transport.request(
        "app_server/session/turn/start", params, TurnStartResponse
    )

    # Assert
    assert starts == ["start"]
    assert started.turn.id == TURN.id


class _AnthropicConfigTransport:
    """A started Anthropic Session's config; records each write."""

    def __init__(self) -> None:
        self.written: list[AgentConfig] = []

    async def request(self, method: str, params: Any, result: Any) -> Any:
        if method == "app_server/session/config/read":
            return ConfigReadResponse(
                config=AgentConfig(
                    completion={
                        "type": "anthropic",
                        "model": "large",
                        "thinking": "high",
                        "base_url": "https://anthropic.example",
                        "api_key_env_var": "ANTHROPIC_API_KEY",
                    }
                )
            )
        self.written.append(params.config)
        return ConfigWriteResponse(config=params.config, last_event_id="")

    @asynccontextmanager
    async def idle_admission(self) -> AsyncIterator[None]:
        yield


class _AppliedSession:
    session_id = SESSION_ID

    async def apply_config(self, config: object, **_: object) -> None:
        return None


@pytest.mark.asyncio
async def test_a_target_switch_writes_the_new_thinking_level_and_keeps_the_endpoint() -> (
    None
):
    """Anthropic's ``thinking`` is a model setting the switch writes, keyed by
    the type the Session runs, whatever the provider's config says now.
    """
    # Prepare
    transport = _AnthropicConfigTransport()
    picked: dict[str, JsonValue] = {"model": "small", "thinking": "low"}
    commands = SessionApiCommands.for_target(
        cast(Any, _AppliedSession()),
        cast(Any, transport),
        cast(Any, None),
        lambda _: (
            lambda running: {
                "completion": {**picked, "thinking": f"low on {running['type']}"},
                "compaction_completion": picked,
            }
        ),
    )

    # Do
    await commands.apply_config(cast(Any, SimpleNamespace(local=None)))

    # Assert
    [written] = transport.written
    assert written.completion == {
        "type": "anthropic",
        "model": "small",
        "thinking": "low on anthropic",
        "base_url": "https://anthropic.example",
        "api_key_env_var": "ANTHROPIC_API_KEY",
    }


@pytest.mark.asyncio
async def test_a_model_write_waits_for_a_turn_the_reopened_session_still_runs() -> None:
    """The Turn a stopped process left runs on: a write would switch its model."""
    # Prepare
    transport = _transport.TargetSessionApiTransport(
        cast(Any, _Attachment()), SESSION_ID, start=None, running_turn_id=TURN.id
    )

    # Do
    with pytest.raises(_transport.SessionTurnActiveError) as refused:
        async with transport.idle_admission():
            pass

    # Assert
    assert refused.value.active_turn_id == TURN.id


class _ConfigTransport:
    def __init__(self) -> None:
        self.written: list[AgentConfig] = []

    async def request(self, method: str, params: Any, result: Any) -> Any:
        if method == "app_server/session/config/read":
            return ConfigReadResponse(config=AgentConfig(completion={"model": "a"}))
        self.written.append(params.config)
        return ConfigWriteResponse(config=params.config, last_event_id="")


@asynccontextmanager
async def _refused() -> AsyncIterator[None]:
    raise _transport.SessionTurnActiveError(
        "The Session runs a Turn", active_turn_id="turn-1"
    )
    yield


@pytest.mark.asyncio
async def test_a_write_the_admission_refuses_sends_nothing_and_an_unchanged_one_asks_none() -> (
    None
):
    """A model write waits for the next Turn; an apply that changes no model
    goes through while one starts.
    """
    # Prepare
    transport = _ConfigTransport()
    writer = SessionConfigWriter(cast(Any, transport), SESSION_ID)

    # Do
    with pytest.raises(_transport.SessionTurnActiveError):
        await writer.update(
            lambda current: current.model_copy(update={"completion": {"model": "b"}}),
            admission=_refused,
        )
    kept = await writer.update(lambda current: current, admission=_refused)

    # Assert
    assert transport.written == []
    assert kept.completion == {"model": "a"}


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
    started = True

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
        provider=None,
        observations=_observations.TargetObservationQueue(),
        pins=cast(Any, None),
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


class _LateReadAttachment:
    """Answers a read only once ``release`` is set; a Turn start at once."""

    def __init__(self) -> None:
        self.release = asyncio.Event()

    async def request(self, method: str, params: Any, result: object) -> _Dumped:
        if method == "app_server/session/turn/start":
            return _Dumped(TurnStartResponse(turn=TURN, last_event_id="event-2"))
        await self.release.wait()
        state = SessionState(
            session=Session(
                id=SESSION_ID,
                root_session_id=SESSION_ID,
                status="waiting",
                created_at=1,
                updated_at=1,
            ),
            active_turn_id=None,
        )
        return _Dumped(SessionReadResponse(state=state, last_event_id="event-1"))


@pytest.mark.asyncio
async def test_a_read_sent_before_a_turn_start_does_not_clear_its_turn() -> None:
    """Its older snapshot would admit a model write during the Turn."""
    # Prepare
    attachment = _LateReadAttachment()
    transport = _transport.TargetSessionApiTransport(
        cast(Any, attachment), SESSION_ID, start=None
    )
    read = asyncio.create_task(
        transport.request(
            "app_server/session/read",
            SessionReadParams(session_id=SESSION_ID),
            SessionReadResponse,
        )
    )
    await asyncio.sleep(0)

    # Do
    await transport.request(
        "app_server/session/turn/start",
        TurnStartParams(session_id=SESSION_ID, message=[TextContentBlock(text="hi")]),
        TurnStartResponse,
    )
    attachment.release.set()
    await read

    # Assert
    assert transport.active_turn_id == TURN.id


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
    started = True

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
        provider=None,
        observations=_observations.TargetObservationQueue(),
        pins=cast(Any, None),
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


@pytest.mark.asyncio
async def test_a_move_write_ends_even_when_its_first_message_is_cancelled() -> None:
    """A Session started where it opened, then moved: cancelling the first
    message while the move is sent must not leave the move unsent.
    """
    # Prepare
    from vibe.app_server._target_session_store import _to_the_end

    sent = asyncio.Event()
    release = asyncio.Event()
    landed: list[str] = []

    async def write() -> None:
        sent.set()
        await release.wait()
        landed.append("moved")

    caller = asyncio.create_task(_to_the_end(write()))
    await sent.wait()

    # Do
    caller.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await caller

    # Assert
    assert landed == ["moved"]


class _SubagentStreamAttachment:
    """A subagent whose stream starts a Turn, then ends before the Turn does,
    and whose read says it still runs it.
    """

    async def request(self, method: str, params: object, result: object) -> _Dumped:
        session = Session(
            id="child-1",
            root_session_id=SESSION_ID,
            status="running",
            created_at=1,
            updated_at=1,
        )
        return _Dumped(
            SessionReadResponse(
                state=SessionState(session=session, active_turn_id="child-turn-1"),
                last_event_id="child-event-1",
            )
        )

    async def read_events(self, params: Any) -> Any:
        yield _Dumped(
            Event(
                event_id="child-event-1",
                emitted_at=1,
                session_id="child-1",
                root_session_id=SESSION_ID,
                payload=TurnStartedEvent(
                    turn=TurnState(id="child-turn-1", status="running", started_at=1)
                ),
            )
        )


@pytest.mark.asyncio
async def test_a_subagents_turn_counts_as_its_own_only_while_its_stream_is_followed() -> (
    None
):
    """The root's Turn stays its own; a subagent no stream follows any more
    has no Turn that counts, as nothing would tell when it ends.
    """
    # Prepare
    transport = _transport.TargetSessionApiTransport(
        cast(Any, _SubagentStreamAttachment()), SESSION_ID, start=None
    )
    stream = transport.read_stream(
        EventsReadParams(session_id="child-1", after_event_id="")
    )

    # Do
    await anext(stream)
    while_followed = (transport.active_turn_id, transport.subagent_turns_run)
    await stream.aclose()
    await transport.request(
        "app_server/session/read",
        SessionReadParams(session_id="child-1"),
        SessionReadResponse,
    )

    # Assert
    assert while_followed == (None, True)
    assert not transport.subagent_turns_run


class _RacingSubagentReadAttachment:
    """A followed subagent read while idle, whose reply comes back after its
    stream started a Turn.
    """

    def __init__(self) -> None:
        self.read_sent = asyncio.Event()
        self.reply = asyncio.Event()

    async def request(self, method: str, params: object, result: object) -> _Dumped:
        self.read_sent.set()
        await self.reply.wait()
        session = Session(
            id="child-1",
            root_session_id=SESSION_ID,
            status="waiting",
            created_at=1,
            updated_at=1,
        )
        return _Dumped(
            SessionReadResponse(
                state=SessionState(session=session, active_turn_id=None),
                last_event_id="child-event-0",
            )
        )

    async def read_events(self, params: Any) -> Any:
        await self.read_sent.wait()
        yield _Dumped(
            Event(
                event_id="child-event-1",
                emitted_at=1,
                session_id="child-1",
                root_session_id=SESSION_ID,
                payload=TurnStartedEvent(
                    turn=TurnState(id="child-turn-1", status="running", started_at=1)
                ),
            )
        )
        await asyncio.Event().wait()


@pytest.mark.asyncio
async def test_a_followed_subagents_older_read_does_not_end_the_turn_its_stream_started() -> (
    None
):
    """Once a stream follows a subagent, only that stream moves its Turn: a
    read sent while it was idle can answer after its stream started a Turn.
    """
    # Prepare
    attachment = _RacingSubagentReadAttachment()
    transport = _transport.TargetSessionApiTransport(
        cast(Any, attachment), SESSION_ID, start=None
    )
    stream = transport.read_stream(
        EventsReadParams(session_id="child-1", after_event_id="child-event-0")
    )
    read = asyncio.create_task(
        transport.request(
            "app_server/session/read",
            SessionReadParams(session_id="child-1"),
            SessionReadResponse,
        )
    )

    # Do
    await anext(stream)
    attachment.reply.set()
    await read
    running = transport.subagent_turns_run
    await stream.aclose()

    # Assert
    assert running


class _StaleSubagentReadAttachment:
    """A subagent whose reads answer with the Turns listed in ``active``, in
    order, and whose stream follows after a Turn that already ended.
    """

    def __init__(self) -> None:
        self.active: list[str | None] = []

    async def request(self, method: str, params: object, result: object) -> _Dumped:
        session = Session(
            id="child-1",
            root_session_id=SESSION_ID,
            status="waiting",
            created_at=1,
            updated_at=1,
        )
        return _Dumped(
            SessionReadResponse(
                state=SessionState(session=session, active_turn_id=self.active.pop(0)),
                last_event_id="child-event-9",
            )
        )

    async def read_events(self, params: Any) -> Any:
        await asyncio.Event().wait()
        yield


@pytest.mark.asyncio
async def test_a_later_read_clears_a_followed_subagents_turn_a_late_read_left() -> None:
    """A read sent while the subagent ran a Turn that answers just before its
    stream opens, past that Turn's end, leaves the Turn running: the next read
    clears it, so the tree is not kept loaded for good.
    """
    # Prepare
    attachment = _StaleSubagentReadAttachment()
    transport = _transport.TargetSessionApiTransport(
        cast(Any, attachment), SESSION_ID, start=None
    )
    attachment.active = ["child-turn-1", None]
    await transport.request(
        "app_server/session/read",
        SessionReadParams(session_id="child-1"),
        SessionReadResponse,
    )
    stream = transport.read_stream(
        EventsReadParams(session_id="child-1", after_event_id="child-event-9")
    )
    follow = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)

    # Do
    left = transport.subagent_turns_run
    await transport.request(
        "app_server/session/read",
        SessionReadParams(session_id="child-1"),
        SessionReadResponse,
    )
    cleared = not transport.subagent_turns_run
    follow.cancel()
    with suppress(asyncio.CancelledError, StopAsyncIteration):
        await follow
    await stream.aclose()

    # Assert
    assert left
    assert cleared
