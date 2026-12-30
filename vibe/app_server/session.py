from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
import logging
import time
from typing import Any
from uuid import UUID, uuid4

from pydantic import ValidationError

from vibe.app_server._execution import log_failure, run_to_the_end
from vibe.app_server._model import ProtocolModel, validate_backend_wire, validate_wire
from vibe.app_server._streaming import finish_event_queue
from vibe.app_server._turn_input import session_content_blocks
from vibe.app_server.client import AppServerClient, AppServerConnectionClosed
from vibe.app_server.client_state import ClientBootstrap, ClientSessionState
from vibe.app_server.client_tools import ClientToolHandler
from vibe.app_server.connection import AppServerConnection, AppServerResourceConnection
from vibe.app_server.events import (
    AppServerEvent,
    CallbackRequested,
    EventSequenceError,
    HistoryEntryAdded,
    HistoryEntryUpdated,
    SessionCompacted,
    SessionContextCleared,
    SessionUpdated,
    StatsUpdated,
    TurnCompleted,
    parse_server_event,
    reconcile_snapshot,
)
from vibe.app_server.models import (
    ApprovalCallbackOutput,
    ApprovalDecision,
    ApprovalDecisionType,
    CallbackOutput,
    ContentBlock,
    ImageAttachment,
    ImageContentBlock,
    MentionStats,
    PublicCallbackEntry,
    PublicChildSession,
    PublicError,
    PublicHistoryEntry,
    PublicQueuedTurn,
    PublicSessionState,
    PublicTurnQueue,
    PublicTurnStatus,
    ResourceContentBlock,
    TextContentBlock,
    TokenUsage,
    UserDisplayContent,
    UserInputCallbackOutput,
    UserQuestionResult,
)
from vibe.app_server.protocol import (
    AppServerResponseError,
    CallbackCallParams,
    CallbackCallResponse,
    CallbackResult,
    CallbackResultError,
    CallbackResultParams,
    CallbackResultResponse,
    ClientCapabilities,
    ClientInfo,
    ClientToolMethod,
    ClientToolReadTextFileParams,
    ClientToolTerminalCreateParams,
    ClientToolTerminalParams,
    ClientToolWriteTextFileParams,
    ContextInjectParams,
    ContextInjectResponse,
    Notification,
    ProtocolError,
    ProtocolErrorCode,
    RuntimeReadParams,
    RuntimeReadResponse,
    ServerRequest,
    SessionContinueParams,
    SessionContinueResponse,
    SessionKind,
    SessionOptions,
    SessionReadParams,
    SessionReadResponse,
    SessionResumeParams,
    SessionResumeResponse,
    SessionStartParams,
    SessionStartResponse,
    SessionStopParams,
    SessionStopResponse,
    TurnEnqueueParams,
    TurnEnqueueResponse,
    TurnInputEntry,
    TurnInterruptParams,
    TurnInterruptResponse,
    TurnQueueEditAbandonParams,
    TurnQueueEditAbandonResponse,
    TurnQueueEditCancelParams,
    TurnQueueEditCancelResponse,
    TurnQueueEditSaveParams,
    TurnQueueEditSaveResponse,
    TurnQueueEditStartParams,
    TurnQueueEditStartResponse,
    TurnQueueReadParams,
    TurnQueueReadResponse,
    TurnQueueRemoveParams,
    TurnQueueRemoveResponse,
    TurnQueueReplaceParams,
    TurnQueueReplaceResponse,
    TurnQueueResumeParams,
    TurnQueueResumeResponse,
    TurnQueueSteerParams,
    TurnQueueSteerResponse,
    TurnRetryParams,
    TurnRetryResponse,
    TurnStartParams,
    TurnStartResponse,
    TurnSteerParams,
    TurnSteerResponse,
    TurnUserInputEntry,
)
from vibe.app_server.resources import AppServerResources
from vibe.user_content import UserResource


@dataclass(frozen=True, slots=True)
class _StreamClosed:
    error: Exception | None = None


@dataclass(frozen=True, slots=True)
class _PublishedEvent:
    generation: int
    event: AppServerEvent


type _QueuedEvent = _PublishedEvent | _StreamClosed

logger = logging.getLogger(__name__)

_EVENT_QUEUE_MAX_SIZE = 256

# Only the cancellation path is bounded, and not to make a wedged interrupt succeed --
# it cannot. `act()` awaits `interrupt()` from inside `except (CancelledError, GeneratorExit)`, so a
# teardown that never returns also never re-raises, and the canceller waiting on the
# task wedges too. The deadline keeps one stuck turn from spreading up the call chain.
# Callers that are not unwinding await `interrupt()` unbounded, on purpose.
_INTERRUPT_ON_CANCEL_TIMEOUT_SECONDS = 5.0

# A starting turn (attach + turn/start in flight) has no id to interrupt yet;
# `interrupt()` waits this long for it to surface instead of dropping the cancel.
_INTERRUPT_WAIT_FOR_TURN_START_SECONDS = 30.0


class AppServerTurnError(RuntimeError):
    def __init__(self, error: PublicError | None) -> None:
        self.error = error or PublicError(message="App-server turn failed")
        super().__init__(self.error.message)


@dataclass(frozen=True, slots=True)
class SessionExitSummary:
    session_id: str | None
    usage: TokenUsage


class AppServerSession:  # noqa: PLR0904
    def __init__(
        self,
        client: AppServerClient,
        bootstrap: ClientBootstrap,
        client_info: ClientInfo,
        capabilities: ClientCapabilities,
        session_options: SessionOptions,
        client_tool_handler: ClientToolHandler | None = None,
        client_factory: Callable[[], AppServerClient] | None = None,
        close_server: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        if capabilities.client_tools and client_tool_handler is None:
            raise ValueError("Client tool capabilities require a client tool handler")
        self._state = ClientSessionState(bootstrap)
        self._connection = AppServerConnection(
            client,
            self._state,
            client_info,
            capabilities,
            session_options,
            client_factory=client_factory,
        )
        resource_connection = AppServerResourceConnection(
            self._connection, self._ensure_attached
        )
        self.resources = AppServerResources(resource_connection, self._state)
        self._event_generation = 0
        self._consumed_turn_id: str | None = None
        self._starting_turn = False
        self._turn_started = asyncio.Event()
        self._turn_started.set()
        self._callback_sessions: dict[str, str] = {}
        self._open_callbacks: dict[str, asyncio.Event] = {}
        self._events: asyncio.Queue[_QueuedEvent] = asyncio.Queue(
            maxsize=_EVENT_QUEUE_MAX_SIZE
        )
        self._unsolicited_events: asyncio.Queue[_QueuedEvent] = asyncio.Queue(
            maxsize=_EVENT_QUEUE_MAX_SIZE
        )
        self._message_task: asyncio.Task[None] | None = None
        self._handling_unsolicited_event = False
        self._closing = False
        self._close_server = close_server
        self._client_tool_handler = client_tool_handler
        self._client_request_tasks: set[asyncio.Task[None]] = set()

    @classmethod
    async def start(
        cls,
        client: AppServerClient,
        *,
        client_info: ClientInfo,
        capabilities: ClientCapabilities,
        session_options: SessionOptions | None = None,
        resume_session_id: str | None = None,
        continue_session: bool = False,
        client_tool_handler: ClientToolHandler | None = None,
        client_factory: Callable[[], AppServerClient] | None = None,
        close_server: Callable[[], Awaitable[None]] | None = None,
    ) -> AppServerSession:
        from vibe.app_server.host import AppServerHost

        host = await AppServerHost.connect(
            client,
            client_info=client_info,
            capabilities=capabilities,
            session_options=session_options,
            resume_session_id=resume_session_id,
            continue_session=continue_session,
            client_tool_handler=client_tool_handler,
            client_factory=client_factory,
            close_server=close_server,
        )
        try:
            return await host.open_session()
        except BaseException:
            await run_to_the_end(
                log_failure(host.close(), "close app-server host after open failed"),
                reraise_cancelled=False,
            )
            raise

    @classmethod
    async def open(  # noqa: PLR0913 - keyword-only session options and lifecycle hooks
        cls,
        client: AppServerClient,
        *,
        client_info: ClientInfo,
        capabilities: ClientCapabilities,
        session_options: SessionOptions | None = None,
        resume_session_id: str | None = None,
        continue_session: bool = False,
        interrupt_left_turn: bool = False,
        session_kind: SessionKind = SessionKind.NORMAL,
        client_tool_handler: ClientToolHandler | None = None,
        client_factory: Callable[[], AppServerClient] | None = None,
        close_server: Callable[[], Awaitable[None]] | None = None,
    ) -> AppServerSession:
        if resume_session_id is not None and continue_session:
            raise ValueError("Cannot resume a specific session and continue the latest")
        agent_config = session_options or SessionOptions()
        if continue_session:
            state = validate_wire(
                SessionContinueResponse,
                await client.request(
                    "session/continue", SessionContinueParams(agent_config=agent_config)
                ),
            ).state
        elif resume_session_id is None:
            state = validate_wire(
                SessionStartResponse,
                await client.request(
                    "session/start",
                    SessionStartParams(agent_config=agent_config, kind=session_kind),
                ),
            ).state
        else:
            state = validate_wire(
                SessionResumeResponse,
                await client.request(
                    "session/resume",
                    SessionResumeParams(
                        session_id=resume_session_id,
                        agent_config=agent_config,
                        interrupt_left_turn=interrupt_left_turn,
                    ),
                ),
            ).state
        try:
            bootstrap = await _read_bootstrap(client, state)
            session = cls(
                client,
                bootstrap,
                client_info,
                capabilities,
                agent_config,
                client_tool_handler,
                client_factory,
                close_server=close_server,
            )
            session._connection.adopt_initialized_session(state.session.id)
            await session._ensure_attached()
            return session
        except BaseException:
            if close_server is not None:
                await run_to_the_end(
                    log_failure(
                        close_server(),
                        f"close in-process app server after opening {state.session.id} failed",
                    ),
                    reraise_cancelled=False,
                )
            raise

    @property
    def session_id(self) -> str:
        return self._state.session_id

    @property
    def cwd(self) -> str:
        cwd = self.state.session.cwd
        if cwd is None:
            raise RuntimeError("The active app-server session has no working directory")
        return cwd

    @property
    def state(self) -> PublicSessionState:
        return self._state.state

    @property
    def history(self) -> list[PublicHistoryEntry]:
        return self._state.projection.history

    @property
    def turn_queue(self) -> PublicTurnQueue:
        return self.state.turn_queue

    @property
    def child_sessions(self) -> tuple[PublicChildSession, ...]:
        return tuple(self.state.child_sessions)

    @property
    def turn_active(self) -> bool:
        return self._starting_turn or any(
            turn.status is PublicTurnStatus.IN_PROGRESS
            for turn in self.state.turns or []
        )

    @property
    def active_turn_id(self) -> str | None:
        return self._active_public_turn_id()

    def exit_summary(self) -> SessionExitSummary:
        session_log = self.resources.runtime.session_log
        session_id = (
            session_log.session_id
            if session_log.enabled and session_log.persisted
            else None
        )
        return SessionExitSummary(
            session_id=session_id, usage=self._state.usage_since_baseline()
        )

    async def connect(self) -> None:
        await self._ensure_attached()

    def act(
        self,
        message: str,
        client_message_id: str | None = None,
        *,
        auto_title: str | None = None,
        images: list[ImageAttachment] | None = None,
        resources: list[UserResource] | None = None,
        user_display_content: UserDisplayContent | None = None,
        mention_stats: MentionStats | None = None,
        injected: bool = False,
    ) -> AsyncGenerator[AppServerEvent]:
        return self._run_turn(
            "turn/start",
            TurnStartParams(
                session_id=self.session_id,
                message=_content_blocks(message, images, resources),
                injected=injected,
                client_user_message_id=client_message_id,
                auto_title=auto_title,
                user_display_content=user_display_content,
                mention_stats=mention_stats,
            ),
            TurnStartResponse,
        )

    def retry(
        self, expected_turn_id: str, instructions: str = ""
    ) -> AsyncGenerator[AppServerEvent]:
        return self._run_turn(
            "turn/retry",
            TurnRetryParams(
                session_id=self.session_id,
                expected_turn_id=expected_turn_id,
                instructions=instructions,
            ),
            TurnRetryResponse,
        )

    async def _run_turn(
        self,
        method: str,
        params: TurnStartParams | TurnRetryParams,
        response_model: type[TurnStartResponse] | type[TurnRetryResponse],
    ) -> AsyncGenerator[AppServerEvent]:
        if self.turn_active:
            raise RuntimeError("A turn is already running")
        # Mark the turn as starting before the prologue, so a cancel arriving
        # during attach waits for the turn to surface (see interrupt()).
        self._starting_turn = True
        self._turn_started.clear()
        try:
            client = await self._ensure_attached()
            request = asyncio.ensure_future(client.request(method, params))
            try:
                raw = await asyncio.shield(request)
            except asyncio.CancelledError:
                await self._interrupt_abandoned_turn(request, response_model)
                raise
            except AppServerResponseError:
                await self._requeue_events_as_unsolicited()
                raise
            turn = validate_wire(response_model, raw).turn
            self._state.projection.begin_turn(turn)
            self._consumed_turn_id = turn.id
        finally:
            self._starting_turn = False
            self._turn_started.set()
        try:
            while True:
                item = await self._events.get()
                if isinstance(item, _StreamClosed):
                    raise item.error or RuntimeError(
                        "App-server event stream closed unexpectedly"
                    )
                if item.generation != self._event_generation:
                    continue
                event = item.event
                if isinstance(event, TurnCompleted) and event.turn.id == turn.id:
                    self._consumed_turn_id = None
                    await self.resources.runtime.refresh()
                    if event.turn.status is PublicTurnStatus.FAILED:
                        raise AppServerTurnError(event.turn.error)
                    return
                yield event
        # Closing the stream early (cancel, error or break) interrupts the turn.
        except (asyncio.CancelledError, GeneratorExit):
            with suppress(Exception):
                await asyncio.wait_for(
                    self.interrupt(), timeout=_INTERRUPT_ON_CANCEL_TIMEOUT_SECONDS
                )
            raise
        finally:
            if self._consumed_turn_id == turn.id:
                self._consumed_turn_id = None

    async def _interrupt_abandoned_turn(
        self,
        request: asyncio.Future[Any],
        response_model: type[TurnStartResponse] | type[TurnRetryResponse],
    ) -> None:
        # The server may already run the turn: wait for its id, then interrupt it.
        with suppress(Exception):
            async with asyncio.timeout(_INTERRUPT_ON_CANCEL_TIMEOUT_SECONDS):
                turn_id = validate_wire(response_model, await request).turn.id
                self._consumed_turn_id = turn_id
                try:
                    await self.interrupt()
                finally:
                    self._consumed_turn_id = None

    async def _requeue_events_as_unsolicited(self) -> None:
        # Events published while a refused turn was starting belong to another turn.
        self._starting_turn = False
        closed: _StreamClosed | None = None
        while True:
            while not self._events.empty():
                item = self._events.get_nowait()
                if isinstance(item, _StreamClosed):
                    closed = item
                else:
                    await self._unsolicited_events.put(item)
            # Lets a publish blocked on the full queue land before the last check.
            await asyncio.sleep(0)
            if self._events.empty():
                break
        if closed is not None:
            self._events.put_nowait(closed)

    @property
    def unsolicited_events_pending(self) -> bool:
        return self._handling_unsolicited_event or not self._unsolicited_events.empty()

    async def events(self) -> AsyncGenerator[AppServerEvent]:
        await self._ensure_attached()
        while True:
            self._handling_unsolicited_event = False
            item = await self._unsolicited_events.get()
            self._handling_unsolicited_event = True
            if isinstance(item, _StreamClosed):
                if self._closing:
                    # Intentional shutdown: end the stream cleanly instead of
                    # raising. A connection dropped during teardown is expected,
                    # and the failed reconnect/resume it may trigger must not be
                    # surfaced to consumers as an error.
                    return
                raise item.error or RuntimeError(
                    "App-server event stream closed unexpectedly"
                )
            if item.generation != self._event_generation:
                continue
            event = item.event
            if isinstance(event, TurnCompleted):
                await self.resources.runtime.refresh()
                if item.generation != self._event_generation:
                    continue
            yield event

    async def enqueue(
        self,
        message: str,
        message_entry_id: str | None = None,
        *,
        idempotency_key: str | None = None,
        images: list[ImageAttachment] | None = None,
        resources: list[UserResource] | None = None,
    ) -> PublicQueuedTurn:
        return await self._queue_turn(
            message,
            message_entry_id,
            idempotency_key=idempotency_key,
            images=images,
            resources=resources,
        )

    async def replace_queued_turn(
        self,
        queue_item_id: str,
        message: str,
        message_entry_id: str | None = None,
        *,
        idempotency_key: str | None = None,
        images: list[ImageAttachment] | None = None,
        resources: list[UserResource] | None = None,
    ) -> PublicQueuedTurn | None:
        try:
            return await self._queue_turn(
                message,
                message_entry_id,
                idempotency_key=idempotency_key,
                images=images,
                resources=resources,
                queue_item_id=queue_item_id,
            )
        except AppServerResponseError as exc:
            if exc.error.code is ProtocolErrorCode.NOT_FOUND:
                return None
            raise

    async def start_queued_turn_edit(
        self, queue_item_id: str, edit_id: UUID
    ) -> TurnQueueEditStartResponse:
        client = await self._ensure_attached()
        response = validate_wire(
            TurnQueueEditStartResponse,
            await client.request(
                "session/turn/queue/edit/start",
                TurnQueueEditStartParams(
                    session_id=self.session_id,
                    queue_item_id=queue_item_id,
                    edit_id=edit_id,
                ),
            ),
        )
        if response.queue_item_id != queue_item_id:
            raise RuntimeError("Queued turn edit changed the queue item identity")
        return response

    async def save_queued_turn_edit(
        self,
        queue_item_id: str,
        edit_id: UUID,
        message: str,
        message_entry_id: str | None = None,
        *,
        idempotency_key: str,
        images: list[ImageAttachment] | None = None,
        resources: list[UserResource] | None = None,
    ) -> PublicQueuedTurn:
        return await self._queue_turn(
            message,
            message_entry_id,
            idempotency_key=idempotency_key,
            images=images,
            resources=resources,
            queue_item_id=queue_item_id,
            edit_id=edit_id,
        )

    async def cancel_queued_turn_edit(self, queue_item_id: str, edit_id: UUID) -> None:
        client = await self._ensure_attached()
        validate_wire(
            TurnQueueEditCancelResponse,
            await client.request(
                "session/turn/queue/edit/cancel",
                TurnQueueEditCancelParams(
                    session_id=self.session_id,
                    queue_item_id=queue_item_id,
                    edit_id=edit_id,
                ),
            ),
        )

    async def abandon_queued_turn_edit(self, queue_item_id: str, edit_id: UUID) -> None:
        client = await self._ensure_attached()
        validate_wire(
            TurnQueueEditAbandonResponse,
            await client.request(
                "session/turn/queue/edit/abandon",
                TurnQueueEditAbandonParams(
                    session_id=self.session_id,
                    queue_item_id=queue_item_id,
                    edit_id=edit_id,
                ),
            ),
        )

    async def _queue_turn(
        self,
        message: str,
        message_entry_id: str | None,
        *,
        idempotency_key: str | None,
        images: list[ImageAttachment] | None,
        resources: list[UserResource] | None,
        queue_item_id: str | None = None,
        edit_id: UUID | None = None,
    ) -> PublicQueuedTurn:
        client = await self._ensure_attached()
        entry_content = session_content_blocks(message, images, resources)
        request_idempotency_key = idempotency_key
        if request_idempotency_key is None:
            request_idempotency_key = (
                str(uuid4())
                if queue_item_id is not None
                else message_entry_id or str(uuid4())
            )
        request_session_id = self.session_id
        entries: list[TurnInputEntry] = [
            TurnUserInputEntry(entry_id=message_entry_id, content=entry_content)
        ]
        if queue_item_id is None:
            response = validate_wire(
                TurnEnqueueResponse,
                await client.request(
                    "session/turn/enqueue",
                    TurnEnqueueParams(
                        idempotency_key=request_idempotency_key,
                        session_id=request_session_id,
                        entries=entries,
                    ),
                ),
            )
        elif edit_id is None:
            response = validate_wire(
                TurnQueueReplaceResponse,
                await client.request(
                    "session/turn/queue/replace",
                    TurnQueueReplaceParams(
                        idempotency_key=request_idempotency_key,
                        session_id=request_session_id,
                        queue_item_id=queue_item_id,
                        entries=entries,
                    ),
                ),
            )
        else:
            response = validate_wire(
                TurnQueueEditSaveResponse,
                await client.request(
                    "session/turn/queue/edit/save",
                    TurnQueueEditSaveParams(
                        idempotency_key=request_idempotency_key,
                        session_id=request_session_id,
                        queue_item_id=queue_item_id,
                        edit_id=edit_id,
                        entries=entries,
                    ),
                ),
            )
        if queue_item_id is not None and response.queue_item_id != queue_item_id:
            raise RuntimeError("Queued turn replacement changed its identity")
        existing = next(
            (
                item
                for item in self.turn_queue.items
                if item.id == response.queue_item_id
            ),
            None,
        )
        queued_turn = PublicQueuedTurn(
            id=response.queue_item_id,
            created_at=(
                existing.created_at
                if existing is not None
                else time.time_ns() // 1_000_000
            ),
            entries=[entry.model_copy(deep=True) for entry in entries],
        )
        if queue_item_id is None:
            self._state.projection.track_queued_turn(
                queued_turn, session_id=request_session_id
            )
        else:
            self._state.projection.replace_queued_turn(queued_turn)
        return queued_turn

    async def read_turn_queue(self) -> PublicTurnQueue:
        client = await self._ensure_attached()
        after_event_id = self._state.projection.last_event_id
        response = validate_wire(
            TurnQueueReadResponse,
            await client.request(
                "session/turn/queue/read",
                TurnQueueReadParams(session_id=self.session_id),
                wait_for_incoming=True,
            ),
        )
        return self._state.projection.adopt_turn_queue(
            response.queue, after_event_id=after_event_id
        )

    async def steer_queued_turn(
        self, queue_item_id: str, expected_turn_id: str
    ) -> TurnQueueSteerResponse:
        client = await self._ensure_attached()
        response = validate_backend_wire(
            TurnQueueSteerResponse,
            await client.request(
                "session/turn/queue/steer",
                TurnQueueSteerParams(
                    session_id=self.session_id,
                    queue_item_id=queue_item_id,
                    expected_turn_id=expected_turn_id,
                ),
                wait_for_incoming=True,
            ),
        )
        if response.queue_item_id != queue_item_id:
            raise RuntimeError("Queued steering changed the queue item identity")
        if response.turn_id != expected_turn_id:
            raise RuntimeError("Queued steering changed the active turn identity")
        return response

    async def remove_queued_turn(self, queue_item_id: str) -> bool:
        client = await self._ensure_attached()
        was_queued = any(item.id == queue_item_id for item in self.turn_queue.items)
        validate_wire(
            TurnQueueRemoveResponse,
            await client.request(
                "session/turn/queue/remove",
                TurnQueueRemoveParams(
                    session_id=self.session_id, queue_item_id=queue_item_id
                ),
            ),
        )
        snapshot = validate_wire(
            SessionReadResponse,
            await client.request(
                "session/read",
                SessionReadParams(session_id=self.session_id),
                wait_for_incoming=True,
            ),
        ).state
        state = (
            self.state
            if self._state.projection.last_event_id > snapshot.event_id
            else snapshot
        )
        was_promoted = any(
            turn.queue_item_id == queue_item_id for turn in state.turns or []
        )
        return (
            was_queued
            and not was_promoted
            and all(item.id != queue_item_id for item in state.turn_queue.items)
        )

    async def resume_turn_queue(self) -> PublicTurnQueue:
        client = await self._ensure_attached()
        validate_wire(
            TurnQueueResumeResponse,
            await client.request(
                "session/turn/queue/resume",
                TurnQueueResumeParams(session_id=self.session_id),
            ),
        )
        return await self.read_turn_queue()

    async def inject_user_context(
        self,
        content: str,
        *,
        as_message: bool = False,
        inject_invoked_skill: bool = False,
        images: list[ImageAttachment] | None = None,
        resources: list[UserResource] | None = None,
        client_message_id: str | None = None,
        mention_stats: MentionStats | None = None,
        require_active_turn: bool = False,
    ) -> list[HistoryEntryAdded]:
        client = await self._ensure_attached()
        blocks = _content_blocks(content, images, resources)
        active_turn_id = self._active_public_turn_id()
        if active_turn_id is not None:
            validate_wire(
                TurnSteerResponse,
                await client.request(
                    "turn/steer",
                    TurnSteerParams(
                        session_id=self.session_id,
                        expected_turn_id=active_turn_id,
                        message=blocks,
                        client_user_message_id=client_message_id,
                        inject_invoked_skill=inject_invoked_skill,
                        mention_stats=mention_stats,
                    ),
                    wait_for_incoming=True,
                ),
            )
            return []
        if require_active_turn:
            raise AppServerResponseError(
                ProtocolError(code=ProtocolErrorCode.CONFLICT, message="No active turn")
            )
        response = validate_wire(
            ContextInjectResponse,
            await client.request(
                "session/context/inject",
                ContextInjectParams(
                    session_id=self.session_id,
                    input=blocks,
                    as_message=as_message,
                    inject_invoked_skill=inject_invoked_skill,
                    client_user_message_id=client_message_id,
                    mention_stats=mention_stats,
                ),
            ),
        )
        return [HistoryEntryAdded(entry) for entry in response.entries]

    async def interrupt(self) -> None:
        active_turn_id = self._active_public_turn_id()
        if active_turn_id is None and self._starting_turn:
            # The turn is still in its prologue, so there is no turn id yet;
            # wait for it to surface instead of dropping the cancel.
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(
                    self._turn_started.wait(),
                    timeout=_INTERRUPT_WAIT_FOR_TURN_START_SECONDS,
                )
            active_turn_id = self._active_public_turn_id()
        if active_turn_id is None:
            return
        client = await self._ensure_attached()
        try:
            validate_wire(
                TurnInterruptResponse,
                await client.request(
                    "turn/interrupt",
                    TurnInterruptParams(
                        session_id=self.session_id, expected_turn_id=active_turn_id
                    ),
                    wait_for_incoming=True,
                ),
            )
        except AppServerResponseError as exc:
            if self._interrupt_already_settled(exc):
                return
            raise

    def _active_public_turn_id(self) -> str | None:
        return next(
            (
                turn.id
                for turn in self.state.turns or []
                if turn.status is PublicTurnStatus.IN_PROGRESS
            ),
            self._consumed_turn_id,
        )

    @staticmethod
    def _interrupt_already_settled(exc: AppServerResponseError) -> bool:
        error = exc.error
        if error.code is ProtocolErrorCode.STALE_TURN:
            return True
        if error.code is not ProtocolErrorCode.CONFLICT:
            return False
        return error.message in {"No active turn", "No matching active turn"}

    async def respond_to_callback(
        self, callback_id: str, output: CallbackOutput
    ) -> None:
        client = await self._ensure_attached()
        params = CallbackResultParams(
            session_id=self._callback_sessions.get(callback_id, self.session_id),
            result=CallbackResult(
                callback_id=callback_id,
                output=output.model_dump(mode="json", by_alias=True),
            ),
        )
        validate_wire(
            CallbackResultResponse, await client.request("callback/result", params)
        )

    async def wait_for_callback_close(self, callback_id: str) -> None:
        """Return once the callback is no longer open, e.g. its approval timed out.

        shortcut: only this session's callbacks are seen closing, so a sub-agent's
        never returns; upgrade once child sessions report their callbacks.
        """
        if (closed := self._open_callbacks.get(callback_id)) is not None:
            await closed.wait()

    async def reject_callback(
        self, callback_id: str, error: CallbackResultError
    ) -> None:
        client = await self._ensure_attached()
        params = CallbackResultParams(
            session_id=self._callback_sessions.get(callback_id, self.session_id),
            result=CallbackResult(callback_id=callback_id, error=error),
        )
        validate_wire(
            CallbackResultResponse, await client.request("callback/result", params)
        )

    async def deny_callback(
        self, callback: PublicCallbackEntry, feedback: str | None = None
    ) -> None:
        match callback.detail.kind:
            case "approval":
                output: CallbackOutput = ApprovalCallbackOutput(
                    decision=ApprovalDecision(type=ApprovalDecisionType.DENY),
                    feedback=feedback,
                )
            case "user_input":
                output = UserInputCallbackOutput(
                    result=UserQuestionResult(answers=[], cancelled=True)
                )
        await self.respond_to_callback(callback.callback_id, output)

    async def resume(self, session_id: str) -> None:
        await self.resources.sessions.resume(
            session_id, on_adopt=self._advance_event_generation
        )
        await self.resources.refresh()

    def _advance_event_generation(self) -> None:
        self._event_generation += 1
        self._consumed_turn_id = None
        self._starting_turn = False
        self._callback_sessions.clear()

    async def compact(self, extra_instructions: str = "") -> str:
        summary = await self.resources.sessions.compact(extra_instructions)
        await self.resources.refresh()
        return summary

    async def clear_history(self) -> None:
        await self.resources.sessions.clear_history()
        await self.resources.refresh()

    async def close(self) -> None:
        stopped = False
        try:
            await self.resources.telemetry.flush()
            self._closing = True
            client = self._connection.current
            if client is not None:
                try:
                    validate_wire(
                        SessionStopResponse,
                        await client.request(
                            "session/stop",
                            SessionStopParams(session_id=self.session_id),
                        ),
                    )
                    stopped = True
                except Exception:
                    logger.warning(
                        "Failed to stop app-server session %s over RPC",
                        self.session_id,
                        exc_info=True,
                    )
        finally:
            self._closing = True
            try:
                await self._connection.close()
            finally:
                try:
                    if not stopped and self._close_server is not None:
                        await self._close_server()
                finally:
                    if self._message_task is not None:
                        with suppress(asyncio.CancelledError):
                            await self._message_task
                        self._message_task = None
                    client_request_tasks = list(self._client_request_tasks)
                    for task in client_request_tasks:
                        task.cancel()
                    if client_request_tasks:
                        await asyncio.gather(
                            *client_request_tasks, return_exceptions=True
                        )
                        self._client_request_tasks.clear()
                    self._close_event_streams()

    async def _ensure_attached(self) -> AppServerClient:
        client = await self._connection.connect()
        if snapshot := self._connection.take_snapshot():
            await self._publish_snapshot(snapshot.previous, snapshot.current)
        if self._message_task is None:
            self._message_task = asyncio.create_task(self._pump_messages())
        return client

    async def _pump_messages(self) -> None:
        while client := self._connection.current:
            error: Exception = AppServerConnectionClosed("App-server connection closed")
            try:
                async for message in client.incoming():
                    match message:
                        case Notification():
                            await self._handle_notification(client, message)
                        case ServerRequest():
                            if message.method == "callback/call":
                                await self._handle_request(message)
                                continue
                            task = asyncio.create_task(self._handle_request(message))
                            self._client_request_tasks.add(task)
                            task.add_done_callback(self._client_request_finished)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                error = exc
            if self._closing:
                self._close_event_streams(error)
                return
            if not await self._connection.reconnect(client):
                self._close_event_streams(error)
                return
            if self._closing:
                self._close_event_streams()
                return
            try:
                await self._ensure_attached()
            except Exception as exc:
                self._close_event_streams(exc)
                return

    async def _handle_notification(
        self, client: AppServerClient, notification: Notification
    ) -> None:
        if await self.resources.consume_notification(notification):
            return
        if server_event := parse_server_event(notification):
            await self._publish_event(server_event)
            return
        try:
            event = self._state.projection.consume(notification)
        except EventSequenceError:
            await self._resync(client)
            return
        if event is None:
            return
        if isinstance(event, StatsUpdated):
            self._state.stats = event.params.stats
            self._state.context_window = event.params.context_window
        if isinstance(event, SessionContextCleared):
            self._state.reset_usage_baseline()
        if isinstance(event, SessionCompacted | SessionContextCleared):
            self._state.session_log = event.params.session_log
            self._connection.mark_session_attached()
            self._callback_sessions = {
                callback_id: event.params.session_id
                if session_id == event.params.old_session_id
                else session_id
                for callback_id, session_id in self._callback_sessions.items()
            }
        if isinstance(event, SessionUpdated):
            if event.session.title != event.previous.title:
                self._state.session_log = self._state.session_log.model_copy(
                    update={"title": event.session.title}
                )
            if event.session.agent is not None:
                self._state.active_agent = event.session.agent
        if await self.resources.consume_event(event):
            return
        await self._publish_event(event)

    async def _resync(self, client: AppServerClient) -> None:
        generation = self._state.projection.generation
        state = validate_wire(
            SessionReadResponse,
            await client.request(
                "session/read", SessionReadParams(session_id=self.session_id)
            ),
        ).state
        if self._state.projection.generation != generation:
            # A response replaced the projection while this read was in flight
            # — rewinding, compacting and clearing history all do, whether or
            # not they change the session's id. The read answers for the
            # conversation that was left behind, so applying it would put the
            # projection back on it and replay its abandoned turns as freshly
            # added entries. Whatever replaced it handed us a whole state to
            # stand on, and the next event that does not follow from that state
            # asks for another read.
            return
        previous = self._state.projection.state
        self._state.projection.replace_state(state)
        await self._publish_snapshot(previous, state)

    async def _publish_snapshot(
        self, previous: PublicSessionState, current: PublicSessionState
    ) -> None:
        for event in reconcile_snapshot(previous, current):
            # Snapshot resync emits SessionUpdated without the live path's
            # active_agent assignment, so sync it here to match the live path.
            if isinstance(event, SessionUpdated) and event.session.agent:
                self._state.active_agent = event.session.agent
            await self._publish_event(event)

    async def _handle_request(self, request: ServerRequest) -> None:
        client = self._connection.current
        if client is None:
            return
        if request.method == "callback/call":
            await self._handle_callback_request(client, request)
            return
        handler = self._client_tool_handler
        if handler is None:
            await self._respond_method_not_found(client, request)
            return
        try:
            method = ClientToolMethod(request.method)
        except ValueError:
            await self._respond_method_not_found(client, request)
            return
        try:
            result = await self._dispatch_client_tool(handler, method, request.params)
        except ValidationError as exc:
            await client.respond(
                request.id,
                error=ProtocolError(
                    code=ProtocolErrorCode.INVALID_PARAMS, message=str(exc)
                ),
            )
            return
        except Exception as exc:
            await client.respond(
                request.id,
                error=ProtocolError(
                    code=ProtocolErrorCode.INTERNAL_ERROR, message=str(exc)
                ),
            )
            return
        await client.respond(request.id, result)

    @staticmethod
    async def _dispatch_client_tool(
        handler: ClientToolHandler, method: ClientToolMethod, params: object
    ) -> ProtocolModel:
        match method:
            case ClientToolMethod.READ_TEXT_FILE:
                result: ProtocolModel = await handler.read_text_file(
                    validate_wire(ClientToolReadTextFileParams, params)
                )
            case ClientToolMethod.WRITE_TEXT_FILE:
                result = await handler.write_text_file(
                    validate_wire(ClientToolWriteTextFileParams, params)
                )
            case ClientToolMethod.TERMINAL_CREATE:
                result = await handler.create_terminal(
                    validate_wire(ClientToolTerminalCreateParams, params)
                )
            case ClientToolMethod.TERMINAL_WAIT:
                result = await handler.wait_for_terminal_exit(
                    validate_wire(ClientToolTerminalParams, params)
                )
            case ClientToolMethod.TERMINAL_OUTPUT:
                result = await handler.terminal_output(
                    validate_wire(ClientToolTerminalParams, params)
                )
            case ClientToolMethod.TERMINAL_KILL:
                result = await handler.kill_terminal(
                    validate_wire(ClientToolTerminalParams, params)
                )
            case ClientToolMethod.TERMINAL_RELEASE:
                result = await handler.release_terminal(
                    validate_wire(ClientToolTerminalParams, params)
                )
        return result

    @staticmethod
    async def _respond_method_not_found(
        client: AppServerClient, request: ServerRequest
    ) -> None:
        await client.respond(
            request.id,
            error=ProtocolError(
                code=ProtocolErrorCode.METHOD_NOT_FOUND,
                message=f"Unknown server method: {request.method}",
            ),
        )

    async def _handle_callback_request(
        self, client: AppServerClient, request: ServerRequest
    ) -> None:
        try:
            params = validate_wire(CallbackCallParams, request.params)
        except ValidationError as exc:
            await client.respond(
                request.id,
                error=ProtocolError(
                    code=ProtocolErrorCode.INVALID_PARAMS, message=str(exc)
                ),
            )
            return
        callback = params.callback
        self._callback_sessions[callback.callback_id] = callback.session_id
        self._open_callbacks.setdefault(callback.callback_id, asyncio.Event())
        if (
            callback.session_id == self.session_id
            and self._state.projection.ensure_callback(callback)
        ):
            await self._publish_event(HistoryEntryAdded(callback))
        await self._publish_event(CallbackRequested(callback))
        await client.respond(
            request.id, CallbackCallResponse(callback_id=params.callback.callback_id)
        )

    def _client_request_finished(self, task: asyncio.Task[None]) -> None:
        self._client_request_tasks.discard(task)
        if task.cancelled():
            return
        if isinstance(error := task.exception(), Exception):
            self._close_event_streams(error)

    def _close_event_streams(self, error: Exception | None = None) -> None:
        closed = _StreamClosed(error)
        for queue in (self._events, self._unsolicited_events):
            finish_event_queue(queue, closed)

    async def _publish_event(self, event: AppServerEvent) -> None:
        if (
            isinstance(event, HistoryEntryUpdated)
            and isinstance(event.entry, PublicCallbackEntry)
            and event.entry.state.status != "open"
            and (closed := self._open_callbacks.pop(event.entry.callback_id, None))
        ):
            closed.set()
        if isinstance(event, TurnCompleted) and event.turn.id == self._consumed_turn_id:
            self._consumed_turn_id = None
            await self._events.put(_PublishedEvent(self._event_generation, event))
            return
        queue = (
            self._events
            if self._starting_turn or self._consumed_turn_id is not None
            else self._unsolicited_events
        )
        await queue.put(_PublishedEvent(self._event_generation, event))


async def _read_bootstrap(
    client: AppServerClient, state: PublicSessionState
) -> ClientBootstrap:
    return ClientBootstrap(
        state=state,
        runtime=validate_wire(
            RuntimeReadResponse,
            await client.request(
                "runtime/read", RuntimeReadParams(session_id=state.session.id)
            ),
        ),
    )


def _content_blocks(
    text: str,
    images: list[ImageAttachment] | None,
    resources: list[UserResource] | None = None,
) -> list[ContentBlock]:
    blocks: list[ContentBlock] = [
        TextContentBlock(text=text),
        *[ImageContentBlock(attachment=image) for image in images or []],
        *[ResourceContentBlock(resource=resource) for resource in resources or []],
    ]
    return blocks
