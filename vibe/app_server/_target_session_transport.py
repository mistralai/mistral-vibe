"""The Session API transport to a target runtime Session.

Requests and replies cross as JSON between the local and target copies of the
Session API models. The transport also tracks the root's active Turn, the Turns
its subagents run, and the latest queued Turn's details
(``vibe.turn_details``). A new Session starts only on its first command; until
then reads are answered locally and the stream waits. Its bookmark is ``""``
until an event follows the start, as the stream follows from the start: a
command that adds no event, such as context between Turns, would otherwise
leave a read's bookmark one the stream never brings.

A ``session/read`` without a history or Turn page gets none (empty ones before
the Session starts), as from the local runtime, whose answer the app server is
written against. The target runtime
answers a missing page with every entry, so the transport asks for its smallest
page and drops it: a read for the bookmark or the active Turn then costs the
same however long the Session is.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Sequence
from contextlib import aclosing, asynccontextmanager, suppress
import logging
import time
from typing import Any, cast
from uuid import uuid4

from mistralai.vibe.harness.app_server.session import procedures as target_procedures
from mistralai.vibe.harness.app_server.session.local import LocalManagerAttachment
from mistralai.vibe.harness.app_server.session.models import events as target_events
from mistralai.vibe.harness.app_server.session.transport import (
    SessionBackgroundProcessError,
    SessionTurnActiveError,
)
from pydantic import TypeAdapter

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    BackgroundProcess,
    BackgroundProcessesUpdatedEvent,
    Event,
    EventBatch,
    Page,
    PageRequest,
    Session,
    SessionModel,
    SessionState,
    ToolDefinition,
    TurnStartedEvent,
    TurnTerminatedEvent,
)
from mistralai_vibe_local_harness.session_api.app_server.session.models.events import (
    TransportStreamItem,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    BackgroundProcessOutputChunk,
    BackgroundProcessOutputParams,
    BackgroundProcessStopParams,
    CallbacksTreeResponse,
    EventsReadParams,
    MessageSendParams,
    MessageSendResponse,
    SessionCompactParams,
    SessionCompactResponse,
    SessionHistoryListResponse,
    SessionReadParams,
    SessionReadResponse,
    SessionTurnsListResponse,
    SubagentsListResponse,
    TurnStartParams,
    TurnStartResponse,
    TurnSteerParams,
)
from mistralai_vibe_local_harness.session_protocol import JsonValue
from mistralai_vibe_local_harness.vibe._session_api_extensions import (
    NOTICE,
    TURN_DETAILS,
    StreamBatch,
    VibeExtensionEvent,
    VibeSessionReadResponse,
)
from vibe.app_server._dispatch import validate_params
from vibe.app_server._time import now_ms

logger = logging.getLogger(__name__)

_STREAM_ITEM: TypeAdapter[TransportStreamItem] = TypeAdapter(TransportStreamItem)
_SMALLEST_PAGE = PageRequest(limit=1)
type StartSession = Callable[[], Awaitable[str]]
"""Start the Session in the target runtime; returns the start's event ID."""


class TargetSessionApiTransport:
    """The Session API of one target Session."""

    def __init__(
        self,
        attachment: LocalManagerAttachment,
        session_id: str,
        *,
        start: StartSession | None,
        running_turn_id: str | None = None,
        pending_title: Callable[[], str | None] = lambda: None,
    ) -> None:
        """``start`` is set for a new Session; a reopened one is already started.
        ``pending_title`` is the title it gets once started.

        ``running_turn_id`` is a Turn the reopened Session still runs, which a
        model write waits for (``idle_admission``).
        """
        self._attachment = attachment
        self._session_id = session_id
        self._start = start
        self._pending_title = pending_title
        self._start_lock = asyncio.Lock()
        # Held by a Turn start (``turn/start``, ``send_context_turn``) until it
        # records its Turn, and by a write that must not land during one
        # (``idle_admission``).
        self._admission = asyncio.Lock()
        self._started = asyncio.Event()
        self._start_event_id = ""
        self._created_at = now_ms()
        if start is None:
            self._started.set()
        self.active_turn_id: str | None = running_turn_id
        # Counts the Turn starts recorded, so a read sent before one does not
        # overwrite it with its older snapshot.
        self._turn_starts = 0
        # Whether a Turn ever started while this transport was open.
        self.turned = False
        # A read sent before a process update must not overwrite it.
        self.processes_run = False
        self._process_updates = 0
        # A replayed batch must not revive a Turn that already ended.
        self._ended_turns: set[str] = set()
        # The Turn each subagent runs, from its reads and events, and how many
        # streams of each subagent are followed: only a followed subagent's
        # Turn counts, as only its stream tells when that Turn ends.
        self._subagent_turns: dict[str, str] = {}
        self._subagent_streams: dict[str, int] = {}
        # Counts each subagent's Turn starts its streams brought, so a read
        # sent before one does not undo it, as ``_turn_starts`` does for the
        # root. Never reset: a read may span a stream's end and the next.
        self._subagent_turn_starts: dict[str, int] = {}
        # Entry IDs (also queue item IDs) of queued prompts not yet started.
        self._queued_entries: set[str] = set()
        self._turn_details: dict[str, JsonValue] | None = None
        # The entry ID of the user message last sent as a Turn's input, which
        # its model calls answer. Recorded when the start or steer is sent, so
        # the Turn's first model call has it before its start event arrives.
        self.message_id: str | None = None
        # The app server's tools, declared while the Session is not started:
        # writing them would start it, so its start sends them.
        self.declared_tools: tuple[ToolDefinition, ...] = ()
        self._closed = False
        self._stream_tasks: dict[object, asyncio.Task[object] | None] = {}
        self._stream_exited = asyncio.Event()
        self._notice_queues: dict[
            str, set[asyncio.Queue[StreamBatch | BaseException | None]]
        ] = {}

    def push_notice(
        self, data: dict[str, JsonValue], *, session_id: str | None = None
    ) -> None:
        target_session_id = session_id or self._session_id
        queues = self._notice_queues.get(target_session_id)
        if self._closed or not queues:
            return
        event = VibeExtensionEvent(
            event_id=f"notice-{uuid4().hex}",
            emitted_at=time.time_ns() // 1_000_000,
            session_id=target_session_id,
            type=NOTICE,
            data=data,
        )
        batch = StreamBatch(events=(event,))
        for queue in tuple(queues):
            queue.put_nowait(batch)

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def started(self) -> bool:
        """Whether the Session exists in the target runtime."""
        return self._started.is_set()

    @property
    def starting(self) -> bool:
        """Whether a command is starting the Session in the target runtime, or
        is waiting for that start (``wait_if_starting``).
        """
        return self._start_lock.locked()

    async def wait_if_starting(self) -> None:
        """Wait for the command starting the Session, if any, without starting it."""
        async with self._start_lock:
            pass

    @property
    def subagent_turns_run(self) -> bool:
        """Whether a followed subagent runs a Turn."""
        return any(child in self._subagent_streams for child in self._subagent_turns)

    def _take_execution_metadata(
        self, session_id: str, entry_id: str
    ) -> tuple[str | None, int | None, int | None] | None:
        logger.debug("Target execution facts are not consumed by local child telemetry")
        return None

    async def open(self) -> None:
        """Nothing to open: the manager serves the Session on its first request."""

    async def close(self) -> None:
        self._closed = True
        for queues in tuple(self._notice_queues.values()):
            for queue in tuple(queues):
                queue.put_nowait(None)
        self._started.set()
        await self._attachment.close()
        current = asyncio.current_task()
        while True:
            pending = [
                task
                for task in self._stream_tasks.values()
                if task is not None and task is not current and not task.done()
            ]
            if not pending:
                return
            self._stream_exited.clear()
            await self._stream_exited.wait()

    async def start_queued_turn(
        self, params: TurnStartParams, *, entry_id: str
    ) -> None:
        """Start the Turn of the queued prompt ``entry_id``.

        The start event may arrive before or after the reply, so the entry is
        recorded before sending and the Turn after.
        """
        self._queued_entries.add(entry_id)
        try:
            started = await self.request(
                "app_server/session/turn/start", params, TurnStartResponse
            )
        finally:
            self._queued_entries.discard(entry_id)
        self._record_queued_turn(started.turn.id, entry_id)

    @asynccontextmanager
    async def idle_admission(self) -> AsyncIterator[None]:
        """Hold off Turn starts while the caller writes; refused during a Turn.

        The target accepts a configuration write while a Turn runs, which would
        switch its later model calls: raises ``SessionTurnActiveError`` instead,
        so a pick waits for the next Turn, as on local Sessions.
        """
        async with self._admission:
            if (turn_id := self.active_turn_id) is not None:
                raise SessionTurnActiveError(
                    "The Session runs a Turn", active_turn_id=turn_id
                )
            yield

    async def send_context_turn(self, params: MessageSendParams) -> MessageSendResponse:
        """Start a Turn from context alone, refused while one runs.

        The Session API would steer the context into a running Turn, so the
        check, the send and the record of the new Turn share one admission.
        """
        async with self.idle_admission():
            response = await self._request(
                "app_server/session/message/send", params, MessageSendResponse
            )
            if response.turn_id is not None and response.steered:
                # A Turn this transport had not seen joined the context: the
                # start is refused, and the next check sees that Turn.
                self._record_turn_start(response.turn_id)
                raise SessionTurnActiveError(
                    "The Session runs a Turn", active_turn_id=response.turn_id
                )
            if response.turn_id is not None:
                self._record_turn_start(response.turn_id)
            return response

    async def request[ResultT: SessionModel](
        self, method: str, params: SessionModel, result_type: type[ResultT]
    ) -> ResultT:
        if method == "app_server/session/turn/start":
            async with self._admission:
                return await self._request(method, params, result_type)
        return await self._request(method, params, result_type)

    async def _request[ResultT: SessionModel](
        self, method: str, params: SessionModel, result_type: type[ResultT]
    ) -> ResultT:
        if not self._started.is_set():
            unstarted = self._unstarted_answer(method, params)
            if unstarted is not None:
                if not isinstance(unstarted, result_type):
                    raise TypeError(f"{method} answers {type(unstarted).__name__}")
                return unstarted
            await self.ensure_started()
        previous_message_id = self.message_id
        named: str | None = None
        if (
            isinstance(params, TurnStartParams | TurnSteerParams)
            and params.message is not None
        ):
            if params.message_entry_id is None:
                # Named here, as the local runtime names it, so that every
                # model call of the Turn names the message from the first.
                params = params.model_copy(update={"message_entry_id": str(uuid4())})
            named = self.message_id = params.message_entry_id
        wire = _paged(params).model_dump(mode="json", by_alias=True)
        turn_starts = self._turn_starts
        process_updates = self._process_updates
        subagent_turn_starts = (
            self._subagent_turn_starts.get(params.session_id)
            if isinstance(params, SessionReadParams)
            else None
        )
        try:
            reply = await self._send(method, wire, type(params), result_type)
        except Exception:
            # A refused input started nothing: the running Turn keeps its
            # message, unless a newer input has named another since.
            if named is not None and self.message_id == named:
                self.message_id = previous_message_id
            raise
        result = result_type.model_validate(reply)
        if isinstance(result, SessionReadResponse):
            subagent = result.state.session.id
            if subagent != self._session_id:
                if self._subagent_turn_starts.get(subagent) == subagent_turn_starts:
                    self._set_subagent_turn(subagent, result.state.active_turn_id)
            elif self._turn_starts == turn_starts:
                self._set_active_turn(result.state.active_turn_id)
            if (
                subagent == self._session_id
                and self._process_updates == process_updates
            ):
                self.processes_run = _any_running(result.state.background_processes)
            if self._start_event_id and result.last_event_id == self._start_event_id:
                result = result.model_copy(update={"last_event_id": ""})
        elif isinstance(result, TurnStartResponse):
            self._record_turn_start(result.turn.id)
        if isinstance(params, SessionReadParams | SessionCompactParams) and isinstance(
            result, SessionReadResponse | SessionCompactResponse
        ):
            result = _without_unasked_pages(result, params)
        return result

    async def _send(
        self,
        method: str,
        wire: dict[str, Any],
        params_type: type[SessionModel],
        result_type: type[SessionModel],
    ) -> dict[str, Any]:
        """Send ``wire`` as the target's ``params_type``; return the reply as JSON."""
        target_params = _target_model(params_type)
        target_result = _target_model(result_type)
        reply = await self._attachment.request(
            method, target_params.model_validate(wire), target_result
        )
        return reply.model_dump(mode="json", by_alias=True)

    async def read_with_extensions(
        self, params: SessionReadParams
    ) -> tuple[SessionReadResponse, VibeSessionReadResponse]:
        read = await self.request(
            "app_server/session/read", params, SessionReadResponse
        )
        # A subagent's Turns are started by its parent, never queued here.
        root = params.session_id == self._session_id
        return read, VibeSessionReadResponse(
            session_id=params.session_id,
            last_event_id=read.last_event_id or "",
            extensions={TURN_DETAILS: _by_turn(self._turn_details if root else None)},
        )

    async def read_background_process_output(
        self, params: BackgroundProcessOutputParams
    ) -> AsyncGenerator[BackgroundProcessOutputChunk]:
        """Follow one background process's output, as Vibe's models."""
        if not self._started.is_set():
            raise _no_process(params.process_id)
        chunks = cast(
            AsyncGenerator[target_procedures.BackgroundProcessOutputChunk],
            self._attachment.read_background_process_output(
                validate_params(
                    target_procedures.BackgroundProcessOutputParams,
                    params.model_dump(mode="json", by_alias=True),
                    wire=False,
                )
            ),
        )
        async with aclosing(chunks):
            async for chunk in chunks:
                yield BackgroundProcessOutputChunk.model_validate(
                    chunk.model_dump(mode="json", by_alias=True)
                )

    async def wait_for_active_turn(self) -> None:
        """Wait for the active Turn, if any, to end (e.g. one resumed on reopen)."""
        if not self._started.is_set():
            return
        read = await self.request(
            "app_server/session/read",
            SessionReadParams(session_id=self._session_id),
            SessionReadResponse,
        )
        turn_id = read.state.active_turn_id
        if turn_id is None:
            return
        batches = self.read_stream(
            EventsReadParams(
                session_id=self._session_id, after_event_id=read.last_event_id
            )
        )
        async with aclosing(batches):
            async for _ in batches:
                if turn_id in self._ended_turns:
                    return

    async def read_stream(
        self, params: EventsReadParams
    ) -> AsyncGenerator[StreamBatch]:
        """The Session's events after the bookmark, one batch per target batch."""
        subagent = params.session_id if params.session_id != self._session_id else None
        if subagent is not None:
            self._subagent_streams[subagent] = (
                self._subagent_streams.get(subagent, 0) + 1
            )
        items = cast(AsyncGenerator[TransportStreamItem], self.read_events(params))
        queue: asyncio.Queue[StreamBatch | BaseException | None] = asyncio.Queue()
        session_queues = self._notice_queues.setdefault(params.session_id, set())
        session_queues.add(queue)

        async def _pump() -> None:
            try:
                async with aclosing(items):
                    async for item in items:
                        batch = self._item_batch(item)
                        if batch is not None:
                            queue.put_nowait(batch)
            except asyncio.CancelledError:
                raise
            except BaseException as exc:
                queue.put_nowait(exc)
            else:
                queue.put_nowait(None)

        pump = asyncio.create_task(_pump())
        try:
            while True:
                entry = await queue.get()
                if entry is None:
                    return
                if isinstance(entry, BaseException):
                    raise entry
                yield entry
        finally:
            session_queues.discard(queue)
            if not session_queues:
                self._notice_queues.pop(params.session_id, None)
            if not pump.done():
                pump.cancel()
                with suppress(asyncio.CancelledError):
                    await pump
            if subagent is not None:
                self._unfollow_subagent(subagent)

    def _item_batch(self, item: TransportStreamItem) -> StreamBatch | None:
        if isinstance(item, EventBatch):
            return self._batch(item.events)
        if isinstance(item, Event):
            return self._batch([item])
        return None

    async def read_events(
        self, params: EventsReadParams
    ) -> AsyncGenerator[TransportStreamItem]:
        """The Session's stream items after the bookmark, as Vibe's models.

        Before the Session starts, the stream waits and then follows from the start.
        """
        token = object()
        task = asyncio.current_task()
        on_done = lambda _done: self._stream_exited.set()
        if task is not None:
            task.add_done_callback(on_done)
        self._stream_tasks[token] = task
        try:
            if not self._started.is_set():
                await self._started.wait()
            if self._closed:
                return
            if (
                not params.after_event_id
                and self._start_event_id
                and params.session_id == self._session_id
            ):
                params = params.model_copy(
                    update={"after_event_id": self._start_event_id}
                )
            items = cast(
                AsyncGenerator[target_events.TransportStreamItem],
                self._attachment.read_events(
                    target_procedures.EventsReadParams.model_validate(
                        params.model_dump(mode="json", by_alias=True)
                    )
                ),
            )
            async with aclosing(items):
                while True:
                    try:
                        item = await anext(items)
                    except StopAsyncIteration:
                        return
                    translated = _STREAM_ITEM.validate_python(
                        item.model_dump(mode="json", by_alias=True)
                    )
                    # Do not block close() while suspended at yield in the caller.
                    self._stream_tasks.pop(token, None)
                    self._stream_exited.set()
                    try:
                        yield translated
                    finally:
                        self._stream_tasks[token] = task
        finally:
            self._stream_tasks.pop(token, None)
            if task is not None:
                task.remove_done_callback(on_done)
            self._stream_exited.set()

    async def ensure_started(self) -> None:
        async with self._start_lock:
            if self._start is None:
                return
            self.mark_started(await self._start())

    def mark_started(self, event_id: str) -> None:
        """Record that the Session exists in the target, from its start's
        event ``event_id``; the start calls it as soon as the target holds it.
        """
        self._start_event_id = event_id
        self._start = None
        self._started.set()

    def _unstarted_answer(
        self, method: str, params: SessionModel
    ) -> SessionModel | None:
        """An empty, waiting answer to a read for an unstarted Session, which
        has no background process to stop.
        """
        match method:
            case "app_server/session/read":
                session = Session(
                    id=self._session_id,
                    root_session_id=self._session_id,
                    title=self._pending_title(),
                    status="waiting",
                    created_at=self._created_at,
                    updated_at=self._created_at,
                )
                state = SessionState(session=session, history=Page(), turns=Page())
                return SessionReadResponse(state=state, last_event_id="")
            case "app_server/session/history/list":
                return SessionHistoryListResponse(page=Page())
            case "app_server/session/turns/list":
                return SessionTurnsListResponse(page=Page())
            case "app_server/subagents/list":
                return SubagentsListResponse()
            case "app_server/session/callbacks/tree":
                return CallbacksTreeResponse(session_id=self._session_id, callbacks=[])
            case "app_server/session/backgroundProcess/stop":
                assert isinstance(params, BackgroundProcessStopParams)
                raise _no_process(params.process_id)
        return None

    def _batch(self, events: Sequence[Event]) -> StreamBatch:
        """Batch ``events``, with each queued Turn's details just before its start.

        The batch's last event is the next read's bookmark, so it must be a
        target event.
        """
        items: list[Event | VibeExtensionEvent] = []
        for event in events:
            payload = event.payload
            if event.session_id != self._session_id:
                self._follow_subagent_turn(event)
            elif isinstance(payload, TurnStartedEvent):
                self._record_turn_start(payload.turn.id)
                details = self._queued_turn_details(payload)
                if details is not None:
                    items.append(
                        VibeExtensionEvent(
                            event_id=f"{event.event_id}:{TURN_DETAILS}",
                            emitted_at=event.emitted_at,
                            session_id=event.session_id,
                            type=TURN_DETAILS,
                            data=details,
                        )
                    )
            elif isinstance(payload, TurnTerminatedEvent):
                self._ended_turns.add(payload.turn.id)
                if payload.turn.id == self.active_turn_id:
                    self.active_turn_id = None
            elif isinstance(payload, BackgroundProcessesUpdatedEvent):
                self._process_updates += 1
                self.processes_run = _any_running(payload.processes)
            items.append(event)
        return StreamBatch(events=tuple(items))

    def _follow_subagent_turn(self, event: Event) -> None:
        """Record the Turn a subagent starts or ends in its own stream."""
        payload = event.payload
        if isinstance(payload, TurnStartedEvent):
            starts = self._subagent_turn_starts.get(event.session_id, 0)
            self._subagent_turn_starts[event.session_id] = starts + 1
            self._set_subagent_turn(event.session_id, payload.turn.id)
        elif isinstance(payload, TurnTerminatedEvent):
            self._ended_turns.add(payload.turn.id)
            if self._subagent_turns.get(event.session_id) == payload.turn.id:
                del self._subagent_turns[event.session_id]

    def _unfollow_subagent(self, session_id: str) -> None:
        """One stream of the subagent ended; with the last, forget its Turn,
        whose end no stream will tell.
        """
        followers = self._subagent_streams.pop(session_id, 0) - 1
        if followers > 0:
            self._subagent_streams[session_id] = followers
        else:
            self._subagent_turns.pop(session_id, None)

    def _set_subagent_turn(self, session_id: str, turn_id: str | None) -> None:
        if turn_id is None or turn_id in self._ended_turns:
            self._subagent_turns.pop(session_id, None)
        else:
            self._subagent_turns[session_id] = turn_id

    def _record_turn_start(self, turn_id: str) -> None:
        self._turn_starts += 1
        self._set_active_turn(turn_id)

    def _set_active_turn(self, turn_id: str | None) -> None:
        if turn_id in self._ended_turns:
            return
        self.active_turn_id = turn_id
        self.turned = self.turned or turn_id is not None

    def _queued_turn_details(
        self, event: TurnStartedEvent
    ) -> dict[str, JsonValue] | None:
        turn = event.turn
        latest = self._turn_details
        if latest is not None and latest["turnId"] == turn.id:
            return latest
        entry_id = next(
            (id_ for id_ in turn.history_entry_ids if id_ in self._queued_entries), None
        )
        if entry_id is None:
            return None
        return self._record_queued_turn(turn.id, entry_id)

    def _record_queued_turn(self, turn_id: str, entry_id: str) -> dict[str, JsonValue]:
        latest = self._turn_details
        if latest is not None and latest["turnId"] == turn_id:
            return latest
        self._turn_details = {
            "turnId": turn_id,
            "inputEntryId": entry_id,
            "queueItemId": entry_id,
            "stopReason": None,
        }
        return self._turn_details


def _paged(params: SessionModel) -> SessionModel:
    """``params``, with the history and Turn pages a read or a compaction did not ask for as the
    smallest ones: the app server reads the state it replies with itself. A runtime that does not
    take them ignores them, as every Session model ignores a field it does not know, and answers
    whole.
    """
    if not isinstance(params, SessionReadParams | SessionCompactParams):
        return params
    return params.model_copy(
        update={
            "history": params.history or _SMALLEST_PAGE,
            "turns": params.turns or _SMALLEST_PAGE,
        }
    )


def _without_unasked_pages[ReplyT: SessionReadResponse | SessionCompactResponse](
    read: ReplyT, params: SessionReadParams | SessionCompactParams
) -> ReplyT:
    """``read``, the reply to a read or a compaction, without the pages ``params`` did not ask
    for (see ``_paged``).
    """
    update: dict[str, Any] = {}
    if params.history is None:
        update["history"] = None
    if params.turns is None:
        update["turns"] = None
    if not update:
        return read
    return read.model_copy(update={"state": read.state.model_copy(update=update)})


def _target_model(model: type[SessionModel]) -> type[Any]:
    """The target runtime's model of the same name as ``model``."""
    try:
        return getattr(target_procedures, model.__name__)
    except AttributeError:
        raise TypeError(f"The target runtime has no {model.__name__}") from None


def _any_running(processes: Sequence[BackgroundProcess]) -> bool:
    return any(process.status == "running" for process in processes)


def _no_process(process_id: str) -> SessionBackgroundProcessError:
    return SessionBackgroundProcessError(
        "process_not_found",
        f"The Session has no background process {process_id!r}",
        process_id=process_id,
    )


def _by_turn(details: dict[str, JsonValue] | None) -> dict[str, JsonValue]:
    if details is None:
        return {}
    return {cast(str, details["turnId"]): details}


__all__ = ["TargetSessionApiTransport"]
