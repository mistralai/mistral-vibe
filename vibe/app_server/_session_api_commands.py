"""The commands the adapter sends through the Session API.

``SessionApiCommands`` sends one root Session's Turn, callback, compaction and
model-switch commands, and the tools the app server runs, with replies shaped
like the Runtime's own. Every ``config/write`` goes through one
``SessionConfigWriter``, so two changes never undo each other. Its stream
raises ``SessionEventGapError`` when it cannot resume. ``rename_session`` and
``delete_session`` use the catalog. Commands the API cannot carry go to the
Runtime directly: on a local Session, display content and an ``injected`` Turn
start; other settings changes and a model switch while a Turn is reserved.
"""

from __future__ import annotations

import asyncio
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Mapping,
    Sequence,
)
import contextlib
from contextlib import AbstractAsyncContextManager, aclosing, asynccontextmanager
from dataclasses import replace
from functools import partial
import json
import logging
import os
from typing import TYPE_CHECKING, Any, Literal, Protocol, assert_never, cast

from pydantic import JsonValue, TypeAdapter

from mistralai_vibe_local_harness.protocol import RustHarnessConfig
from mistralai_vibe_local_harness.session_api.app_server.session import (
    UnsupportedSessionProcedureError,
)
from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    AgentHarnessState,
    CallbackResult as ApiCallbackResult,
    ContentBlock,
    EmbeddedResourceContentBlock,
    HookDefinition,
    ImageContentBlock,
    MaterializedSkillDefinition,
    McpSourceConfiguration,
    MistralConnectorConfiguration,
    ProtocolError,
    ResourceLinkContentBlock,
    Session,
    SessionModel,
    SubagentHarnessState,
    TextContentBlock,
    ToolDefinition,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    BranchingRewindParams as ApiRewindParams,
    BranchingRewindResponse as ApiRewindResponse,
    CallbackResultParams as ApiCallbackResultParams,
    CallbackResultResponse as ApiCallbackResultResponse,
    CatalogDeleteParams,
    CatalogDeleteResponse,
    CatalogRenameParams,
    CatalogRenameResponse,
    ContextMessage,
    EventsReadParams,
    InstructionsDeleteParams as ApiInstructionsDeleteParams,
    InstructionsDeleteResponse as ApiInstructionsDeleteResponse,
    InstructionsUpsertParams as ApiInstructionsUpsertParams,
    InstructionsUpsertResponse as ApiInstructionsUpsertResponse,
    MessageSendParams as ApiMessageSendParams,
    SessionCompactParams as ApiCompactParams,
    SessionCompactResponse as ApiCompactResponse,
    SessionReadParams as ApiReadParams,
    SessionReadResponse as ApiReadResponse,
    TurnInterruptParams as ApiInterruptParams,
    TurnInterruptResponse as ApiInterruptResponse,
    TurnStartParams as ApiTurnStartParams,
    TurnStartResponse as ApiTurnStartResponse,
    TurnSteerParams as ApiTurnSteerParams,
    TurnSteerResponse as ApiTurnSteerResponse,
)
from mistralai_vibe_local_harness.session_api.app_server.session.transport import (
    ChildSessionProcedureRefusedError,
    SessionCallbackRejectedError,
    SessionCallbackSettledError,
    SessionConfigRejectedError,
    SessionIdempotencyConflictError,
    SessionTurnConflictError,
)
from mistralai_vibe_local_harness.session_protocol import (
    BackgroundProcessOutputRead,
    BackgroundProcessOutputResult,
    BackgroundProcessStopResult,
)
from mistralai_vibe_local_harness.vibe import (
    HarnessConfigurationRejectedError,
    HarnessSessionError,
    HarnessSessionNotFoundError,
    HarnessStaleTurnError,
    HarnessTurnConflictError,
    HarnessTurnQueueIdempotencyConflictError,
    SessionConfig,
    UnifiedHarnessSessionBackend,
    UnifiedHarnessSessionBackendHost,
)
from mistralai_vibe_local_harness.vibe._runtime_config import LocalRuntimeAdapterConfig
from mistralai_vibe_local_harness.vibe._session_api_config import (
    COMPLETION_FIELDS_APPLIED,
    AppliedCompletion,
    SessionConfigRejectedError as LocalSessionConfigRejectedError,
)
from mistralai_vibe_local_harness.vibe._session_api_events import (
    SessionApiEventGapError,
)
from mistralai_vibe_local_harness.vibe._session_api_extensions import StreamBatch
from mistralai_vibe_local_harness.vibe._session_api_transport import (
    ChildSessions,
    LocalSessionApiTransport,
    session_api_view_of,
)
from vibe.app_server._config_writer import SessionConfigWriter
from vibe.app_server._context_turn import ContextTurnStartParams
from vibe.app_server._delivery_receipts import strip_delivery_envelope
from vibe.app_server._dispatch import validate_params
from vibe.app_server._runtime_host_port import target_unsupported
from vibe.app_server._session_api_processes import (
    ProcessRefusals,
    local_process_refusals,
    read_process_output,
    stop_process,
)
from vibe.app_server._session_api_projection import INJECTED
from vibe.app_server._session_commands import (
    Accepted,
    CommandResult,
    DirectCommands,
    SessionCommands,
    StartedTurn,
    accepted,
    turn_started,
)
from vibe.app_server._session_projection import CLIENT_INTERRUPT
from vibe.app_server._target_display_content import (
    with_block_meta,
    with_display_content,
)
from vibe.app_server._target_images import inline_image_files
from vibe.app_server._time import now_ms
from vibe.app_server.approvals.gate import ListedSubagent
from vibe.app_server.models import (
    ContentBlock as VibeContentBlock,
    ImageContentBlock as VibeImageContentBlock,
    InlineImageSource,
    TextContentBlock as VibeTextContentBlock,
    UserInputCallbackOutput,
)
from vibe.app_server.protocol import (
    CallbackResult,
    CallbackResultParams,
    TurnInterruptParams,
    TurnStartParams,
    TurnSteerParams,
)
from vibe.user_content import UserBlobResource, UserResourceLink, UserTextResource

if TYPE_CHECKING:
    from pathlib import Path

    from mistralai.vibe.harness.app_server.session import (
        MistralConnectorConfiguration as AgentMistralConnectorConfiguration,
    )

    from mistralai_vibe_local_harness.session_protocol import JsonObject
    from vibe.app_server._runtime_session_port import RuntimeSessionPort
    from vibe.app_server._target_runtime_session import TargetRuntimeSession
    from vibe.app_server._target_session_transport import TargetSessionApiTransport
    from vibe.app_server.approvals import ApprovalTransport

logger = logging.getLogger(__name__)


# A Session API reply names an opaque API event ID, which Vibe clients cannot
# use, so the adapter reports its own last event ID instead.
_ACCEPTED = CommandResult(response=Accepted(accepted=True, last_event_id=None))


type RefusalTranslation = Callable[
    [Callable[[], Awaitable[str | None]]], AbstractAsyncContextManager[None]
]
"""Turns a runtime's Session API refusals into the Runtime errors the adapter maps.

It receives a reader of the active Turn ID, which a Turn conflict names.
"""


class SessionEventGapError(LookupError):
    """The Session's event stream cannot resume after the cursor it was given.

    The runtime no longer holds the events after it, or never gave it. Nothing
    changed on the Session: read it again, then follow the stream from the new
    read's bookmark.
    """


type StreamGapTranslation = Callable[[], AbstractAsyncContextManager[None]]
"""Turns a runtime's own "cannot resume after this cursor" error into
``SessionEventGapError``."""


AGENT_INSTRUCTIONS_KEY = "vibe.agent"
"""The key a target Session holds the running agent's instructions under, while
it runs another agent than the one its instructions were built for."""


type TargetModelWrite = Callable[[AgentHarnessState], Mapping[str, JsonValue]]
"""The ``AgentHarnessState`` fields of a model write, for the ``AgentHarnessState`` the
Session runs: its completion type names the model settings its own way. No
fields write nothing. ``subagents``, the agent types as JSON, rides along with
them when the Session runs subagents."""


type TargetModelFields = Callable[[SessionConfig], TargetModelWrite | None]
"""The ``AgentHarnessState`` fields that carry Vibe's model on a target Session.

``None`` while the Session does not exist in the target runtime yet: its start
builds the whole Agent from Vibe's settings then.
"""


class SessionApiCommands(SessionCommands):  # noqa: PLR0904 - implements SessionCommands
    """The Session API commands of one root Session and its subagents.

    Built by ``local`` or ``for_target``, for the runtime the Session runs on.
    """

    def __init__(  # noqa: PLR0913 - one collaborator per concern, all keyword-only
        self,
        session: RuntimeSessionPort,
        children: ChildSessions | None = None,
        *,
        transport: LocalSessionApiTransport | TargetSessionApiTransport,
        refusals: RefusalTranslation | None = None,
        stream_gaps: StreamGapTranslation | None = None,
        process_refusals: ProcessRefusals = local_process_refusals,
        on_target: bool = False,
        approvals: ApprovalTransport | None = None,
        target_model: TargetModelFields | None = None,
        target_admission: Callable[[], AbstractAsyncContextManager[None]] | None = None,
        direct: DirectCommands | None = None,
    ) -> None:
        self._session = session
        self._children = children
        self._direct = direct
        self._on_target = on_target
        self._target_model = target_model
        self._target_admission = target_admission or contextlib.nullcontext
        self.approvals = approvals
        """Set when the approval gate answers the Session's approvals."""
        self.transport = transport
        self.refusals: RefusalTranslation = refusals or _runtime_errors
        self._stream_gaps: StreamGapTranslation = stream_gaps or _runtime_stream_gaps
        self._process_refusals = process_refusals
        self._config = SessionConfigWriter(transport, session.session_id)
        self._known_subagents: set[str] = set()
        self._opened = False
        self._open_lock = asyncio.Lock()
        self._starting_turns: set[asyncio.Future[None]] = set()
        self.runtime_generation_check: Callable[[str | None], None] | None = None

    def _check_runtime_generation(self, expected: str | None) -> None:
        if self.runtime_generation_check is not None:
            self.runtime_generation_check(expected)

    def _target_image_roots(self) -> Sequence[Path] | None:
        if not self._on_target:
            return None
        return cast("TargetRuntimeSession", self._session).image_source_roots

    async def _push_target_capabilities(self) -> None:
        await self._session.push_mcp_capabilities()
        await self._session.push_connector_capabilities()
        push_hooks = cast(
            "Callable[[], Awaitable[None]] | None",
            getattr(self._session, "push_hook_capabilities", None),
        )
        if push_hooks is not None:
            await push_hooks()

    @property
    def on_target(self) -> bool:
        """Whether the Session runs on the target runtime."""
        return self._on_target

    async def is_unstarted_on_target(self) -> bool:
        """Whether the Session runs on the target runtime and no command has
        started it there: the Session exists there from its first prompt, so a
        command that reaches the runtime would start it.

        Waits for a start in flight: the first prompt, from the moment it is
        admitted (``ensure_open``, the capability pushes and the runtime's
        reply to its start), and any other command that holds the transport's
        start lock, such as an injected context. A start that fails or is
        cancelled before the runtime holds the Session leaves it unstarted.
        """
        if not self._on_target:
            return False
        target = cast("TargetSessionApiTransport", self.transport)
        while True:
            if self._starting_turns:
                await asyncio.wait(tuple(self._starting_turns))
            elif target.starting:
                await target.wait_if_starting()
            else:
                return not target.started

    @asynccontextmanager
    async def _admitting_first_turn(self) -> AsyncIterator[None]:
        if not self._on_target:
            yield
            return
        if cast("TargetSessionApiTransport", self.transport).started:
            yield
            return
        marker: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._starting_turns.add(marker)
        try:
            yield
        finally:
            self._starting_turns.discard(marker)
            marker.set_result(None)

    def translate_stream_gaps(self) -> contextlib.AbstractAsyncContextManager[None]:
        return self._stream_gaps()

    @classmethod
    def local(
        cls,
        session: UnifiedHarnessSessionBackend,
        host: UnifiedHarnessSessionBackendHost | None = None,
    ) -> SessionApiCommands:
        """The commands of a local runtime Session, over its local transport."""
        return cls(
            session,
            host,
            transport=LocalSessionApiTransport(
                session, session_api_view_of(session), children=host
            ),
            direct=DirectCommands(session, host),
        )

    @classmethod
    def for_target(
        cls,
        session: RuntimeSessionPort,
        transport: TargetSessionApiTransport,
        approvals: ApprovalTransport,
        model: TargetModelFields,
    ) -> SessionApiCommands:
        """The commands of a target runtime Session.

        The approval gate answers its approvals. Display content goes in the
        first block's ``meta`` (``_target_display_content``).
        ``model`` gives the settings a model switch writes.
        """
        from vibe.app_server._target_session_errors import (
            process_refusals,
            target_refusals,
            target_stream_gaps,
        )

        return cls(
            session,
            None,
            transport=transport,
            refusals=partial(target_refusals, session.session_id),
            stream_gaps=target_stream_gaps,
            process_refusals=process_refusals,
            on_target=True,
            approvals=approvals,
            target_model=model,
            target_admission=transport.idle_admission,
        )

    async def ensure_open(self) -> None:
        async with self._open_lock:
            if self._opened:
                return
            await self.transport.open()
            self._opened = True

    async def close(self) -> None:
        if self._opened:
            await self.transport.close()
            self._opened = False

    async def read_stream(self, params: EventsReadParams) -> AsyncIterator[StreamBatch]:
        """The Session's event stream after ``params.after_event_id``.

        Raises ``SessionEventGapError`` when it cannot resume after that
        cursor, whichever runtime serves the Session.
        """
        stream = cast(AsyncGenerator[StreamBatch], self.transport.read_stream(params))
        async with self._stream_gaps(), aclosing(stream):
            async for batch in stream:
                yield batch

    async def stop_background_process(
        self, session_id: str, process_id: str
    ) -> BackgroundProcessStopResult:
        await self._require_known_session(session_id)
        await self.ensure_open()
        try:
            return await stop_process(
                self.transport, self._process_refusals, session_id, process_id
            )
        except UnsupportedSessionProcedureError as exc:
            # The Session API stops only a loaded subagent's processes.
            if (
                session_id == self._session.session_id
                or self._children is None
                or self._children.live_child(self._session.session_id, session_id)
                is not None
            ):
                raise
            raise HarnessSessionError(
                "subagent_not_loaded",
                "The subagent that started this process is not loaded",
                details={"process_id": process_id},
            ) from exc

    async def read_background_process_output(
        self, session_id: str, request: BackgroundProcessOutputRead
    ) -> BackgroundProcessOutputResult:
        await self._require_known_session(session_id)
        await self.ensure_open()
        if request.from_end and self._direct is not None:
            # The Session API streams from the oldest output kept: the local
            # runtime reads the newest page at once.
            return await self._direct.read_background_process_output(
                session_id, request
            )
        return await read_process_output(
            self.transport, self._process_refusals, session_id, request
        )

    async def start_turn(
        self, params: TurnStartParams, *, content_meta: JsonObject | None = None
    ) -> CommandResult[StartedTurn]:
        if not self._on_target:
            if content_meta is not None:
                self._check_runtime_generation(params.expected_runtime_generation)
                return turn_started(
                    await self._session.start_turn(
                        strip_delivery_envelope(params), content_meta=content_meta
                    )
                )
            if params.user_display_content is not None or params.injected:
                # The local transport takes no display content.
                self._check_runtime_generation(params.expected_runtime_generation)
                return turn_started(
                    await self._session.start_turn(strip_delivery_envelope(params))
                )
        if self._on_target and isinstance(params, ContextTurnStartParams):
            return await self._start_context_turn(params)
        message = with_display_content(
            await api_blocks(params.message, image_roots=self._target_image_roots()),
            params.user_display_content,
        )
        if params.injected:
            # Vibe's own prompt, which the projection hides.
            content_meta = {**(content_meta or {}), INJECTED: True}
        if content_meta:
            message = [with_block_meta(block, content_meta) for block in message]
        context_messages = list(params.context_messages)
        async with self._admitting_first_turn():
            await self.ensure_open()
            if self._on_target:
                await self._push_target_capabilities()
            async with self.refusals(self._active_turn_id):
                self._check_runtime_generation(params.expected_runtime_generation)
                response = await self.transport.request(
                    "app_server/session/turn/start",
                    ApiTurnStartParams(
                        idempotency_key=params.idempotency_key,
                        session_id=params.session_id,
                        message_entry_id=params.client_user_message_id,
                        message=message,
                        context_messages=context_messages,
                    ),
                    ApiTurnStartResponse,
                )
        return CommandResult(
            response=StartedTurn(
                id=response.turn.id,
                session_id=params.session_id,
                # The Session API's TurnState may omit it, for example while a
                # runtime's pre-turn Hook is still deciding.
                started_at=response.turn.started_at or now_ms(),
                input_entry_id=(
                    None
                    if params.injected or not response.turn.history_entry_ids
                    else response.turn.history_entry_ids[0]
                ),
            )
        )

    async def _start_context_turn(
        self, params: ContextTurnStartParams
    ) -> CommandResult[StartedTurn]:
        """Start the Turn of a context-only input, which the local runtime records
        as a context message that clients read as written by the harness.

        A running Turn refuses it, as on the local runtime: the Session API
        would steer the context into that Turn instead, so the target
        transport checks and sends under one admission.
        """
        content = with_display_content(
            await api_blocks(params.message, image_roots=self._target_image_roots()),
            params.user_display_content,
        )
        await self.ensure_open()
        await self._push_target_capabilities()
        transport = cast("TargetSessionApiTransport", self.transport)
        async with self.refusals(self._active_turn_id):
            self._check_runtime_generation(params.expected_runtime_generation)
            response = await transport.send_context_turn(
                ApiMessageSendParams(
                    idempotency_key=params.idempotency_key,
                    session_id=params.session_id,
                    context_messages=[
                        *params.context_messages,
                        ContextMessage(content=content),
                    ],
                )
            )
        if response.turn_id is None:
            raise HarnessSessionError("turn_not_started", "The Session started no Turn")
        return CommandResult(
            response=StartedTurn(
                id=response.turn_id, session_id=params.session_id, started_at=now_ms()
            )
        )

    async def steer_turn(
        self, params: TurnSteerParams, *, content_meta: JsonObject | None = None
    ) -> CommandResult[Accepted]:
        if not self._on_target:
            if content_meta is not None:
                self._check_runtime_generation(params.expected_runtime_generation)
                return accepted(
                    await self._session.steer_turn(
                        strip_delivery_envelope(params), content_meta=content_meta
                    )
                )
            if params.user_display_content is not None:
                # The local transport takes no display content.
                self._check_runtime_generation(params.expected_runtime_generation)
                return accepted(
                    await self._session.steer_turn(strip_delivery_envelope(params))
                )
        if await self.is_unstarted_on_target():
            # Nothing to steer, and sending it would start the Session.
            raise HarnessStaleTurnError(None)
        message = with_display_content(
            await api_blocks(params.message, image_roots=self._target_image_roots()),
            params.user_display_content,
        )
        if content_meta:
            message = [with_block_meta(block, content_meta) for block in message]
        context_messages = list(params.context_messages)
        await self.ensure_open()
        async with self.refusals(self._active_turn_id):
            self._check_runtime_generation(params.expected_runtime_generation)
            await self.transport.request(
                "app_server/session/turn/steer",
                ApiTurnSteerParams(
                    idempotency_key=params.idempotency_key,
                    session_id=params.session_id,
                    expected_turn_id=params.expected_turn_id,
                    message_entry_id=params.client_user_message_id,
                    message=message,
                    context_messages=context_messages,
                ),
                ApiTurnSteerResponse,
            )
        return _ACCEPTED

    async def steer_context(self, session_id: str, turn_id: str, text: str) -> None:
        if await self.is_unstarted_on_target():
            raise HarnessStaleTurnError(None)
        await self.ensure_open()
        async with self.refusals(self._active_turn_id):
            await self.transport.request(
                "app_server/session/turn/steer",
                ApiTurnSteerParams(
                    session_id=session_id,
                    expected_turn_id=turn_id,
                    context_messages=[
                        ContextMessage(content=[TextContentBlock(text=text)])
                    ],
                ),
                ApiTurnSteerResponse,
            )

    async def start_scheduled_turn(
        self, params: TurnStartParams, loop_id: str, *, content_meta: JsonObject | None
    ) -> CommandResult[StartedTurn]:
        """A fired ``/loop``: on a target Session, a Turn start with its marker."""
        if not self._on_target:
            return turn_started(
                await self._session.start_scheduled_turn(
                    params, loop_id, content_meta=content_meta
                )
            )
        return await self.start_turn(params, content_meta=content_meta)

    async def interrupt_turn(
        self, params: TurnInterruptParams, *, reason: str | None = None
    ) -> CommandResult[Accepted]:
        await self._require_known_session(params.session_id)
        if await self.is_unstarted_on_target():
            raise HarnessStaleTurnError(None)
        await self.ensure_open()
        interrupt = ApiInterruptParams(
            session_id=params.session_id,
            expected_turn_id=params.expected_turn_id,
            # Default to the reason the direct path's runtime records, so both
            # paths agree on a client's interrupt (goal accounting checks
            # USER_INTERRUPT_REASONS).
            reason=CLIENT_INTERRUPT if reason is None else reason,
        )
        try:
            async with self.refusals(partial(self._active_turn_id, params.session_id)):
                await self.transport.request(
                    "app_server/session/turn/interrupt", interrupt, ApiInterruptResponse
                )
        except UnsupportedSessionProcedureError as exc:
            if (
                params.session_id != self._session.session_id
                and self._children is not None
                and self._children.live_child(
                    self._session.session_id, params.session_id
                )
                is None
            ):
                raise HarnessStaleTurnError(None) from exc
            raise
        return _ACCEPTED

    async def respond_to_callback(
        self, params: CallbackResultParams
    ) -> CommandResult[Accepted]:
        """Answer a callback of this Session or of one of its subagents."""
        await self._require_known_session(params.session_id)
        await self.ensure_open()
        async with self.refusals(self._active_turn_id):
            await self.transport.request(
                "app_server/session/callback/result",
                validate_params(
                    ApiCallbackResultParams,
                    {
                        "sessionId": params.session_id,
                        "result": params.result.model_dump(mode="json", by_alias=True),
                    },
                    wire=False,
                ),
                ApiCallbackResultResponse,
            )
        return _ACCEPTED

    async def answer_question(
        self, params: CallbackResultParams, callback_id: str
    ) -> CommandResult[Accepted]:
        """Answer a question to the user, the ``client_tool`` callback
        ``callback_id``, with the client's answer in ``params``.
        """
        await self._require_known_session(params.session_id)
        await self.ensure_open()
        async with self.refusals(self._active_turn_id):
            await self.transport.request(
                "app_server/session/callback/result",
                ApiCallbackResultParams(
                    session_id=params.session_id,
                    result=question_answer(callback_id, params.result),
                ),
                ApiCallbackResultResponse,
            )
        return _ACCEPTED

    async def compact(self, instructions: str | None) -> ApiCompactResponse:
        await self.ensure_open()
        async with self.refusals(self._active_turn_id):
            return await self.transport.request(
                "app_server/session/compact",
                ApiCompactParams(
                    session_id=self._session.session_id, instructions=instructions
                ),
                ApiCompactResponse,
            )

    async def rewind(
        self,
        before_message_entry_id: str,
        *,
        idempotency_key: str | None = None,
        running_processes: Literal["refuse", "stop"] = "refuse",
    ) -> ApiRewindResponse:
        await self.ensure_open()
        async with self.refusals(self._active_turn_id):
            return await self.transport.request(
                "app_server/branching/rewind",
                ApiRewindParams(
                    idempotency_key=idempotency_key,
                    session_id=self._session.session_id,
                    before_message_entry_id=before_message_entry_id,
                    running_processes=running_processes,
                ),
                ApiRewindResponse,
            )

    async def running_background_processes(self) -> list[tuple[str, str]]:
        """Running background processes ``(process_id, command)`` on this Session."""
        await self.ensure_open()
        async with self.refusals(self._active_turn_id):
            read = await self.transport.request(
                "app_server/session/read",
                ApiReadParams(session_id=self._session.session_id),
                ApiReadResponse,
            )
        return [
            (process.process_id, process.command)
            for process in read.state.background_processes
            if process.status == "running"
        ]

    async def rename(self, title: str) -> Session:
        """Rename this Session through ``catalog/rename``; see ``rename_session``.

        The local transport does not serve the catalog and refuses it with
        ``UnsupportedSessionProcedureError``: rename a local Session through its
        Host. This serves a transport that does.
        """
        await self.ensure_open()
        return await rename_session(self.transport, self._session.session_id, title)

    async def apply_config(
        self, config: SessionConfig, *, allow_reserved_turn: bool = False
    ) -> None:
        """Apply Vibe's settings: a model switch goes through ``config/write``.

        Any other change goes to the Runtime directly, as does one applied past
        a reserved Turn, because ``config/write`` needs an idle Session. On a
        target Session, the model goes through ``config/write`` and the rest
        stays with the app server: the approval gate reads the approval policy
        from the adapter.
        """
        if self._target_model is not None:
            await self.write_target_model(config)
            await self._session.apply_config(
                config, allow_reserved_turn=allow_reserved_turn
            )
            return
        if (
            not allow_reserved_turn
            and not self._session.ephemeral
            and _is_model_switch(
                self._session.core_config, self._session.adapter_config, config
            )
        ):
            try:
                await self._write_model(config)
            except LocalSessionConfigRejectedError:
                logger.info("config/write refused a model switch; pushing directly")
            else:
                await self._apply_model_alias(config.local.active_model_alias)
                return
        await self._session.apply_config(
            config, allow_reserved_turn=allow_reserved_turn
        )

    async def _apply_model_alias(self, alias: str | None) -> None:
        """Give the Runtime the alias of the model ``config/write`` switched to.

        ``completion`` carries no alias, so the write leaves the Runtime without
        one; pre_llm hooks report it. Best effort: the switch has landed, and a
        Turn or a compaction started since the write refuses this push, so
        hooks then report the model by its name until the next configuration.
        """
        core, local = self._session.core_config, self._session.adapter_config
        if core is None or local is None or local.active_model_alias == alias:
            return
        try:
            await self._session.apply_config(
                SessionConfig(core=core, local=replace(local, active_model_alias=alias))
            )
        except HarnessSessionError:
            logger.info(
                "the model alias waits for the next configuration", exc_info=True
            )

    async def _write_model(self, config: SessionConfig) -> None:
        """Write the model, its settings and its resolved limits to ``completion``."""
        await self.ensure_open()
        facts = config.core.settings.context.model_facts

        def with_model(current: AgentHarnessState) -> AgentHarnessState:
            # The write is the whole configuration: a key the new model leaves
            # unset, such as ``top_p``, must not keep the previous model's value.
            return current.model_copy(
                update={
                    "completion": {
                        **_kept_by_switch(current.completion),
                        **AppliedCompletion.of(config.local.active_model, facts).dump(),
                    },
                    "auto_compact_threshold": facts.compaction_threshold,
                }
            )

        await self._config.update(with_model)

    async def write_target_model(self, config: SessionConfig) -> None:
        """Write ``config``'s model to a target Session; nothing on a local one.

        Raises ``HarnessConfigurationRejectedError`` when the target refuses it,
        which then leaves the Session as it was, and
        ``HarnessTurnConflictError`` while a Turn runs.
        """
        if (target_model := self._target_model) is not None:
            await self._write_target_model(target_model(config))

    async def _write_target_model(self, write: TargetModelWrite | None) -> None:
        """Write a target Session's model fields, built by ``write`` for the
        completion type it runs; ``None`` writes nothing.

        Raises ``HarnessConfigurationRejectedError`` when the target refuses
        them, for example for a model the conversation does not fit, and
        ``HarnessTurnConflictError`` while a Turn runs, which parks the pick.
        """
        if write is None:
            return
        async with self.refusals(self._active_turn_id):
            await self._config.update(
                partial(_with_target_model, write=write),
                admission=self._target_admission,
            )

    async def write_tools(self, tools: Sequence[ToolDefinition]) -> bool:
        """Make ``tools`` the Session's ``AgentHarnessState.tools``; ``False`` when
        they are only recorded for an unstarted target Session's start, which
        may fail to write those declared while it starts: write them again once
        it started.

        The app server is the only client that declares tools on its Sessions,
        so it owns the whole list: a group an earlier process declared and this
        one no longer provides (an agent socket's, a client plugin's) is
        dropped. Raises the runtime's refusal: ``SessionTurnConflictError``
        while a Turn runs, or ``SessionConfigRejectedError`` for tools it
        cannot offer.
        """
        await self.ensure_open()
        written = list(tools)
        if self._on_target:
            target = cast("TargetSessionApiTransport", self.transport)
            if not target.started:
                # A write would start the Session: its start sends them instead
                # (``TargetSessionStore._start``).
                target.declared_tools = tuple(written)
                return False
        try:
            if self._on_target:
                # The target takes a write during a Turn: held as a model write
                # is, a running Turn, such as one a stopped process left,
                # keeps the tools it was saved with.
                async with self.refusals(self._active_turn_id):
                    await self._config.update(
                        lambda current: current.model_copy(update={"tools": written}),
                        admission=self._target_admission,
                    )
            else:
                await self._config.update(
                    lambda current: current.model_copy(update={"tools": written})
                )
        except HarnessTurnConflictError as exc:
            # The local runtime refuses it as its own Turn conflict.
            raise SessionTurnConflictError(str(exc)) from exc
        except HarnessConfigurationRejectedError as exc:
            raise SessionConfigRejectedError(
                str(exc), code="invalid_config", fields=("tools",)
            ) from exc
        return True

    async def write_mcps(self, mcps: Mapping[str, McpSourceConfiguration]) -> None:
        written = dict(mcps)
        async with self.refusals(self._active_turn_id):
            await self._config.update(
                lambda current: current.model_copy(update={"mcps": written}),
                admission=self._target_admission,
                force=True,
            )

    async def write_connectors(
        self, connectors: AgentMistralConnectorConfiguration | None
    ) -> None:
        coerced = (
            None
            if connectors is None
            else MistralConnectorConfiguration.model_validate(
                connectors.model_dump(mode="json", by_alias=True)
            )
        )
        async with self.refusals(self._active_turn_id):
            await self._config.update(
                lambda current: current.model_copy(update={"connectors": coerced}),
                admission=self._target_admission,
                force=coerced is not None,
            )

    async def write_hooks(self, hooks: Sequence[Any]) -> None:
        coerced = [
            h
            if isinstance(h, HookDefinition)
            else HookDefinition.model_validate(h.model_dump(mode="json", by_alias=True))
            for h in hooks
        ]
        async with self.refusals(self._active_turn_id):
            await self._config.update(
                lambda current: current.model_copy(update={"hooks": coerced}),
                admission=self._target_admission,
            )

    async def write_plugins(
        self,
        build: Callable[
            [AgentHarnessState], tuple[Sequence[Any], str | None, Mapping[str, Any]]
        ],
    ) -> None:
        def _apply(current: AgentHarnessState) -> AgentHarnessState:
            skills, skill_catalog_fingerprint, subagents = build(current)
            coerced_skills = [
                s
                if isinstance(s, MaterializedSkillDefinition)
                else MaterializedSkillDefinition.model_validate(
                    s.model_dump(mode="json", by_alias=True)
                )
                for s in skills
            ]
            return current.model_copy(
                update={
                    "skills": coerced_skills,
                    "skill_catalog_fingerprint": skill_catalog_fingerprint,
                    "builtins": current.builtins.model_copy(update={"skills": True}),
                    "subagents": {
                        k: v
                        if isinstance(v, SubagentHarnessState)
                        else SubagentHarnessState.model_validate(
                            v.model_dump(mode="json", by_alias=True)
                        )
                        for k, v in subagents.items()
                    },
                }
            )

        async with self.refusals(self._active_turn_id):
            await self._config.update(
                _apply, admission=self._target_admission, force=True
            )

    async def write_agent_instructions(self, content: str | None) -> None:
        """Hold ``content`` as a target Session's agent instructions, or drop
        them (None).

        A target Session keeps the instructions it started with, so an agent
        switch gives the model the running agent's instructions under the
        ``AGENT_INSTRUCTIONS_KEY`` key: the next Turn reads them, and a
        compaction keeps them. Dropping them tells the model they no longer
        apply.
        """
        await self.ensure_open()
        session_id = self._session.session_id
        async with self.refusals(self._active_turn_id):
            if content is None:
                await self.transport.request(
                    "app_server/session/instructions/delete",
                    ApiInstructionsDeleteParams(
                        session_id=session_id, key=AGENT_INSTRUCTIONS_KEY
                    ),
                    ApiInstructionsDeleteResponse,
                )
                return
            await self.transport.request(
                "app_server/session/instructions/upsert",
                ApiInstructionsUpsertParams(
                    session_id=session_id, key=AGENT_INSTRUCTIONS_KEY, content=content
                ),
                ApiInstructionsUpsertResponse,
            )

    async def move_to(self, workdir: str, config: SessionConfig) -> None:
        """Move the Session to ``workdir``, on the ``config`` built there.

        A ``config/write`` that changes ``workdir`` is a move on the target
        runtime. The same write carries the folder's instructions and the
        model ``config`` runs, written as ``write_target_model`` writes it, as
        a local move pushes its whole configuration; the rest, the permission
        policy included, stays.
        """
        await self.ensure_open()
        target_model = self._target_model

        def moved(current: AgentHarnessState) -> AgentHarnessState:
            if write is not None:
                current = _with_target_model(current, write=write)
            return current.model_copy(
                update={
                    "workdir": workdir,
                    "instructions": config.core.system_instructions,
                }
            )

        # Refused as the model write is refused: the target's refusal as the
        # Runtime's, and only while no Turn runs.
        async with self.refusals(self._active_turn_id):
            write = None if target_model is None else target_model(config)
            await self._config.update(moved, admission=self._target_admission)
        # The moved instructions are built for the agent the Session runs: the
        # instructions an agent switch held under a key no longer apply.
        session = cast("TargetRuntimeSession", self._session)
        if session.instructions_agent is None:
            return
        built_for = None
        try:
            await self.write_agent_instructions(None)
        except Exception:
            # The move has landed. Saved as built for the agent it runs, the
            # next Turn boundary, or a reopen, drops the key.
            agents = session.context.agents
            built_for = None if agents is None else agents.active_agent.name
            logger.warning(
                "Could not drop the agent instructions of moved Session %s",
                session.session_id,
                exc_info=True,
            )
        try:
            await session.persist_instructions_agent(built_for)
        except Exception:
            logger.warning(
                "Could not save the agent instructions of moved Session %s",
                session.session_id,
                exc_info=True,
            )

    async def enter_folder(self, workdir: str) -> None:
        """Move a target Session to ``workdir`` from one of its Turn's tool calls,
        as ``enter_worktree`` moves a local Session: the move lands before the
        Turn's next model call. Only ``workdir`` changes; the Session keeps the
        instructions and model it runs, as a local Session keeps the
        configuration it was derived with.

        Raises the runtime's refusal, such as ``SessionBusyError`` while a
        background process or a subagent runs. A write that fails after the
        runtime committed the move, such as when only saving its read model
        fails, counts as the move: the Session runs in ``workdir``.
        """
        await self.ensure_open()

        def moved(current: AgentHarnessState) -> AgentHarnessState:
            return current.model_copy(update={"workdir": workdir})

        # No idle admission: the target lands a move written during a Turn
        # between two of its steps.
        async with self.refusals(self._active_turn_id):
            try:
                await self._config.update(moved)
            except Exception:
                if not await self.runs_in(workdir):
                    raise
                logger.warning("A Session move committed, then failed", exc_info=True)

    async def runs_in(self, workdir: str) -> bool:
        """Whether the runtime's configuration names ``workdir``: where a move
        whose write failed or was interrupted left the Session. False when the
        configuration cannot be read.
        """
        try:
            # Changing nothing, it only reads the configuration.
            current = await self._config.update(lambda current: current)
        except Exception:
            logger.warning(
                "Could not read where a failed move left the Session", exc_info=True
            )
            return False
        return current.workdir is not None and os.path.normpath(
            current.workdir
        ) == os.path.normpath(workdir)

    async def answer_client_tool(
        self, session_id: str, result: ApiCallbackResult
    ) -> None:
        """Answer a ``client_tool`` callback of this Session or of one of its subagents.

        Raises ``SessionCallbackSettledError`` when the callback already closed,
        for example because its Turn was interrupted.

        A target Session has no index of its subagents here: the tool bridge
        answers only the callbacks its tree's streams carried, as the approval
        gate answers a subagent's approvals.
        """
        if not self._on_target:
            await self._require_known_session(session_id)
        await self.ensure_open()
        await self.transport.request(
            "app_server/session/callback/result",
            ApiCallbackResultParams(session_id=session_id, result=result),
            ApiCallbackResultResponse,
        )

    async def _require_known_session(self, session_id: str) -> None:
        """Refuse a Session that is neither this one nor one of its subagents.

        A target Session has no Host: the runtime's ``subagents/list`` says
        which IDs are its subagents, as for the approval gate. A subagent
        found stays known, so later calls for it, such as each page of a
        process's output, list once. A failed lookup refuses, as the gate
        fails closed, and is not remembered.
        """
        root_id = self._session.session_id
        if session_id == root_id or session_id in self._known_subagents:
            return
        if self._children is not None:
            if self._children.references_child(root_id, session_id):
                return
        elif (
            self._on_target
            and self.approvals is not None
            and await _lists_subagent(self.approvals, root_id, session_id)
        ):
            self._known_subagents.add(session_id)
            return
        raise HarnessSessionNotFoundError(session_id)

    async def _active_turn_id(self, session_id: str | None = None) -> str | None:
        response = await self.transport.request(
            "app_server/session/read",
            ApiReadParams(
                session_id=self._session.session_id
                if session_id is None
                else session_id
            ),
            ApiReadResponse,
        )
        return response.state.active_turn_id


async def _lists_subagent(
    approvals: ApprovalTransport, root_id: str, session_id: str
) -> bool:
    """Whether ``subagents/list`` lists ``session_id`` under ``root_id``; no on failure."""
    try:
        lookup = await approvals.subagent_profile(root_id, session_id)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning(
            "Subagent lookup for %s failed; refusing it", session_id, exc_info=True
        )
        return False
    return isinstance(lookup, ListedSubagent)


class RequestTransport(Protocol):
    """The slice of ``SessionTransport`` that the catalog commands need."""

    async def request[ResultT: SessionModel](
        self, method: str, params: SessionModel, result_type: type[ResultT]
    ) -> ResultT: ...


async def rename_session(
    transport: RequestTransport, session_id: str, title: str
) -> Session:
    """Give a Session a new title through ``catalog/rename``.

    The title is stripped, and an empty one is refused before any request, as
    the local Host refuses it. Returns the Session as the catalog now lists it.
    Errors go through the same mapping as every other command, so a caller
    handles one set of Runtime errors whatever the command.
    """
    normalized = title.strip()
    if not normalized:
        raise ValueError("Session title cannot be empty.")
    async with _runtime_errors(_no_active_turn):
        response = await transport.request(
            "app_server/catalog/rename",
            CatalogRenameParams(session_id=session_id, title=normalized),
            CatalogRenameResponse,
        )
    return response.session


async def delete_session(
    transport: RequestTransport, session_id: str
) -> CatalogDeleteResponse:
    """Delete a root Session and its subagent Sessions through ``catalog/delete``.

    Errors go through the same mapping as every other command: a subagent's
    Session is refused with the Runtime's own refusal, and an unknown Session
    or one another process holds keep the Runtime's errors.
    """
    async with _runtime_errors(_no_active_turn):
        return await transport.request(
            "app_server/catalog/delete",
            CatalogDeleteParams(session_id=session_id),
            CatalogDeleteResponse,
        )


QUESTION_DELIVERY_FAILED = "callback_delivery_failed"
"""The error code of a question the client refused or could not show."""


def question_answer(callback_id: str, result: CallbackResult) -> ApiCallbackResult:
    """The tool result of a question to the user, from the client's callback result.

    The model reads the answer as JSON text, with the answer as the structured
    output, as on the direct path. An error, such as a client that could not
    show the question, fails the call with the code the direct path fails the
    Turn with; the client's own code is not passed on to the model.
    """
    if result.error is not None:
        return ApiCallbackResult(
            callback_id=callback_id,
            error=ProtocolError(
                code=QUESTION_DELIVERY_FAILED, message=result.error.message
            ),
        )
    answer = UserInputCallbackOutput.model_validate(
        result.output, extra="forbid"
    ).model_dump(mode="json", by_alias=True)["result"]
    return ApiCallbackResult(
        callback_id=callback_id,
        output=answer,
        content=[TextContentBlock(text=json.dumps(answer))],
    )


async def _no_active_turn() -> str | None:
    """A catalog command names no Turn, so a Turn conflict names none either."""
    return None


_SUBAGENTS = TypeAdapter(dict[str, SubagentHarnessState])
_SKILLS = TypeAdapter(list[MaterializedSkillDefinition])


def _with_target_model(
    current: AgentHarnessState, *, write: TargetModelWrite
) -> AgentHarnessState:
    """``current`` with the model fields ``write`` builds for it.

    ``fields`` name the models and their settings; the provider's type,
    endpoint and credential variable stay the Session's own, unless ``fields``
    name a ``type``: a model of another provider, whose type, endpoint and
    credential variable replace them.
    """
    running = {
        "completion": current.completion,
        "compaction_completion": current.compaction_completion or current.completion,
    }
    fields = write(current)
    update: dict[str, object] = {}
    for name, written in fields.items():
        if name == "subagents":
            update[name] = _SUBAGENTS.validate_python(written)
            continue
        if name == "skills":
            update[name] = _SKILLS.validate_python(written)
            continue
        if name not in running:
            update[name] = written
            continue
        written = cast(dict[str, JsonValue], written)
        moved = _PROVIDER_KEYS if "type" in written else frozenset()
        update[name] = {
            **{
                key: value
                for key, value in written.items()
                if key in moved or not _is_kept_by_switch(key, _TARGET_MODEL_SETTINGS)
            },
            **{
                key: value
                for key, value in _kept_by_switch(
                    running[name], _TARGET_MODEL_SETTINGS
                ).items()
                if key not in moved
            },
        }
    return current.model_copy(update=update)


def _is_model_switch(
    core: RustHarnessConfig | None,
    local: LocalRuntimeAdapterConfig | None,
    config: SessionConfig,
) -> bool:
    """Whether ``config`` differs from the running one only by its model.

    A model's route and facts may change, and compaction may follow the model.
    The task ID, plugins and hook bindings are left out: the app server
    derives template values for them, and the Session keeps its own. So are
    the request callbacks: each derivation brings fresh ones, which the adapter
    binds to the same Session sources (``_bind_completion_sources``), and the
    Smart Approve policy, whose counters and classifier route live in the
    Session context. So are the tool groups: a resident Core takes them from
    the Session's own MCP and connector snapshots, and ``apply_config`` never
    pushes them to it, on either path. The classifier's model, pricing,
    levels and budget stay fixed: they configure a utility completion, not the
    active model being switched. Only a resident Session gets here (``ephemeral`` is checked
    first).

    ``config/write`` carries no price, so the Runtime keeps the previous
    model's. A switch that changes the price under a price budget therefore
    goes to the Runtime directly, with the route that carries the new price.
    """
    if core is None or local is None:
        return False
    if config.local.active_model == local.active_model:
        return False
    if (
        local.completion_budget is not None
        and local.completion_budget.max_price is not None
        and config.local.active_model.pricing != local.active_model.pricing
    ):
        return False
    follows = local.compaction_model == local.active_model
    moved = replace(
        local,
        active_model=config.local.active_model,
        # The alias names the model, so it follows it (pre_llm hooks report it).
        active_model_alias=config.local.active_model_alias,
        compaction_model=(
            config.local.active_model if follows else local.compaction_model
        ),
        affinity_id=config.local.affinity_id,
        completion_metadata=config.local.completion_metadata,
        request_sent_sink=config.local.request_sent_sink,
        model_request_sink=config.local.model_request_sink,
        genai_span_sink=config.local.genai_span_sink,
        # Each derivation builds its own Smart Approve policy, and every one
        # reads the Session's counters and adopted classifier route from the
        # context: the running one decides as the new one would.
        tool_policy=config.local.tool_policy,
    )
    if config.local != moved:
        return False
    return _without_model(config.core) == _without_model(core)


def _without_model(core: RustHarnessConfig) -> dict[str, Any]:
    """``core`` without what a model switch changes or the app server templates."""
    dumped = core.model_dump(mode="json")
    dumped.pop("task_id", None)
    dumped.pop("plugins", None)
    # A promoted Core keeps its prompt across ``apply_config``; a model switch
    # with per-model instructions updates it via ``reconfigure_system_instructions``.
    dumped.pop("system_instructions", None)
    dumped["capabilities"].pop("hook_bindings", None)
    dumped["capabilities"].pop("tool_groups", None)
    dumped["settings"]["context"].pop("model_facts", None)
    dumped["settings"]["context"].pop("compaction_model_input_modalities", None)
    return dumped


_TARGET_MODEL_SETTINGS = COMPLETION_FIELDS_APPLIED | {"thinking"}
"""The ``completion`` keys a target Session's model switch writes: the local
runtime's, and Anthropic's thinking level, which the target also applies."""
_PROVIDER_KEYS = frozenset({
    "type",
    "base_url",
    "api_key_env_var",
    "project_id",
    "region",
})
"""The ``completion`` keys that name a provider, which a model of another
provider replaces: its type, endpoint and key, or a Vertex AI project and
region."""


def _is_kept_by_switch(
    key: str, applied: frozenset[str] = COMPLETION_FIELDS_APPLIED
) -> bool:
    """Whether a model switch keeps the running Session's ``completion`` ``key``.

    The provider type, endpoint and credential variable are the Session's, not
    the model's; only a target Session's model of another provider replaces
    them (``_with_target_model``).
    """
    return key == "type" or key not in applied


def _kept_by_switch(
    completion: Mapping[str, JsonValue],
    applied: frozenset[str] = COMPLETION_FIELDS_APPLIED,
) -> dict[str, JsonValue]:
    """The keys of a running Session's ``completion`` a model switch keeps."""
    return {
        key: value
        for key, value in completion.items()
        if _is_kept_by_switch(key, applied)
    }


@asynccontextmanager
async def _runtime_errors(
    active_turn_id: Callable[[], Awaitable[str | None]],
) -> AsyncIterator[None]:
    """Turn the Session API's errors back into the Runtime errors the adapter maps.

    The API's Turn conflict carries no active Turn ID, so it is read back from
    the API state. The API's settled callback error does not say whether the
    callback was closed, unknown or answered differently, so the Runtime's own
    reason is taken from the error's cause. A refusal on a subagent's Session
    that the Runtime raised keeps the Runtime's error, its cause, too.
    """
    try:
        yield
    except SessionTurnConflictError as exc:
        raise HarnessStaleTurnError(await active_turn_id()) from exc
    except SessionIdempotencyConflictError as exc:
        raise HarnessTurnQueueIdempotencyConflictError(exc.idempotency_key) from exc
    except (
        SessionCallbackSettledError,
        SessionCallbackRejectedError,
        ChildSessionProcedureRefusedError,
    ) as exc:
        if isinstance(exc.__cause__, HarnessSessionError):
            raise exc.__cause__ from exc
        raise


@asynccontextmanager
async def _runtime_stream_gaps() -> AsyncIterator[None]:
    """The local runtime's stream gap, as the Session API-level error."""
    try:
        yield
    except SessionApiEventGapError as exc:
        raise SessionEventGapError(str(exc)) from exc


async def api_blocks(
    message: Sequence[VibeContentBlock], *, image_roots: Sequence[Path] | None = None
) -> list[ContentBlock]:
    """Vibe's message blocks in Session API form; ``image_roots``, given on the
    target runtime (``None`` on a local Session), sends an image named by a file
    path as inline data, which that runtime requires, and refuses a file
    outside those roots.
    """
    blocks = [_api_block(block) for block in message]
    if image_roots is None:
        return blocks
    return await inline_image_files(blocks, image_roots)


def _api_block(block: VibeContentBlock) -> ContentBlock:
    if isinstance(block, VibeTextContentBlock):
        return TextContentBlock(text=block.text)
    if isinstance(block, VibeImageContentBlock):
        attachment = block.attachment
        source = attachment.source
        if isinstance(source, InlineImageSource):
            media = attachment.mime_type or "application/octet-stream"
            uri = f"data:{media};base64,{source.data}"
        else:
            uri = source.path
        return ImageContentBlock(uri=uri, media_type=attachment.mime_type)
    match block.resource:
        case UserResourceLink() as link:
            return ResourceLinkContentBlock(
                uri=link.uri,
                name=link.name,
                title=link.title,
                description=link.description,
                media_type=link.media_type,
                size=link.size,
            )
        case UserTextResource() as text:
            return EmbeddedResourceContentBlock(
                uri=text.uri, media_type=text.media_type, text=text.text
            )
        case UserBlobResource() as blob:
            return EmbeddedResourceContentBlock(
                uri=blob.uri, media_type=blob.media_type, blob=blob.blob
            )
        case _:
            assert_never(block.resource)


NOT_INLINE_IMAGE = "An image that is not inline data"


def refuse_images_not_inline(blocks: Iterable[object]) -> None:
    """Refuse an image that is not a ``data:`` URI in a context entry.

    A queued user prompt names its image files instead (``check_queued_images``
    refuses what the queue cannot start). A context entry, such as an invoked
    skill's, is sent as it is, so it must carry its images inline.
    """
    for block in blocks:
        if getattr(block, "type", None) == "image" and not str(
            getattr(block, "uri", "")
        ).startswith("data:"):
            target_unsupported(NOT_INLINE_IMAGE)


__all__ = [
    "RequestTransport",
    "SessionApiCommands",
    "SessionEventGapError",
    "StreamGapTranslation",
    "TargetModelWrite",
    "api_blocks",
    "delete_session",
    "refuse_images_not_inline",
    "rename_session",
]
