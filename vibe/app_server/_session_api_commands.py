"""The commands the adapter sends through the Session API.

``SessionApiCommands`` sends one root Session's Turn, callback, compaction and
model-switch commands, and the tools the app server runs, with replies shaped
like the Runtime's own. Every ``config/write`` goes through one
``SessionConfigWriter``, so two changes never undo each other. Its stream
raises ``SessionEventGapError`` when it cannot resume. ``rename_session`` and
``delete_session`` use the catalog. Commands the API cannot carry go to the
Runtime directly: display content, a local ``injected`` Turn start, other
settings changes and a model switch while a Turn is reserved.
"""

from __future__ import annotations

import asyncio
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Mapping,
    Sequence,
)
import contextlib
from contextlib import AbstractAsyncContextManager, aclosing, asynccontextmanager
from dataclasses import replace
from functools import partial
import json
import logging
from typing import TYPE_CHECKING, Any, Protocol, assert_never, cast

from pydantic import JsonValue

from mistralai_vibe_local_harness.protocol import RustHarnessConfig
from mistralai_vibe_local_harness.session_api.app_server.session import (
    UnsupportedSessionProcedureError,
)
from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    AgentConfig,
    CallbackResult as ApiCallbackResult,
    ContentBlock,
    EmbeddedResourceContentBlock,
    ImageContentBlock,
    ProtocolError,
    ResourceLinkContentBlock,
    Session,
    SessionModel,
    TextContentBlock,
    ToolDefinition,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    CallbackResultParams as ApiCallbackResultParams,
    CallbackResultResponse as ApiCallbackResultResponse,
    CatalogDeleteParams,
    CatalogDeleteResponse,
    CatalogRenameParams,
    CatalogRenameResponse,
    EventsReadParams,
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
    SessionIdempotencyConflictError,
    SessionTurnConflictError,
)
from mistralai_vibe_local_harness.vibe import (
    HarnessSessionError,
    HarnessSessionNotFoundError,
    HarnessStaleTurnError,
    HarnessTurnConflictError,
    HarnessTurnQueueIdempotencyConflictError,
    SessionConfig,
    UnifiedHarnessSessionBackend,
)
from mistralai_vibe_local_harness.vibe._runtime_config import LocalRuntimeAdapterConfig
from mistralai_vibe_local_harness.vibe._session_api_config import (
    COMPLETION_FIELDS_APPLIED,
    AppliedCompletion,
    SessionConfigRejectedError,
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
from vibe.app_server._runtime_host_port import target_unsupported
from vibe.app_server._session_api_projection import INJECTED
from vibe.app_server._session_commands import (
    Accepted,
    CommandResult,
    SessionCommands,
    StartedTurn,
    accepted,
    turn_started,
)
from vibe.app_server._session_projection import CLIENT_INTERRUPT
from vibe.app_server._time import now_ms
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
    from mistralai_vibe_local_harness.session_protocol import JsonObject
    from vibe.app_server._runtime_session_port import RuntimeSessionPort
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


type TargetModelWrite = Callable[[Mapping[str, JsonValue]], Mapping[str, JsonValue]]
"""The ``AgentConfig`` fields of a model write, for the ``completion`` the
Session runs: its type names the model settings its own way. No fields write
nothing."""


type TargetModelFields = Callable[[SessionConfig], TargetModelWrite | None]
"""The ``AgentConfig`` fields that carry Vibe's model on a target Session.

``None`` while the Session does not exist in the target runtime yet: its start
builds the whole Agent from Vibe's settings then.
"""


class SessionApiCommands(SessionCommands):
    """The Session API commands of one root Session and its subagents.

    Built by ``local`` or ``for_target``, for the runtime the Session runs on.
    """

    def __init__(
        self,
        session: RuntimeSessionPort,
        children: ChildSessions | None = None,
        *,
        transport: LocalSessionApiTransport | TargetSessionApiTransport,
        refusals: RefusalTranslation | None = None,
        stream_gaps: StreamGapTranslation | None = None,
        on_target: bool = False,
        approvals: ApprovalTransport | None = None,
        target_model: TargetModelFields | None = None,
        target_admission: Callable[[], AbstractAsyncContextManager[None]] | None = None,
    ) -> None:
        self._session = session
        self._children = children
        self._on_target = on_target
        self._target_model = target_model
        self._target_admission = target_admission or contextlib.nullcontext
        self.approvals = approvals
        """Set when the approval gate answers the Session's approvals."""
        self.transport = transport
        self.refusals: RefusalTranslation = refusals or _runtime_errors
        self._stream_gaps: StreamGapTranslation = stream_gaps or _runtime_stream_gaps
        self._config = SessionConfigWriter(transport, session.session_id)
        self._opened = False
        self._open_lock = asyncio.Lock()

    @property
    def on_target(self) -> bool:
        """Whether the Session runs on the target runtime."""
        return self._on_target

    @classmethod
    def local(
        cls,
        session: UnifiedHarnessSessionBackend,
        children: ChildSessions | None = None,
    ) -> SessionApiCommands:
        """The commands of a local runtime Session, over its local transport."""
        return cls(
            session,
            children,
            transport=LocalSessionApiTransport(
                session, session_api_view_of(session), children=children
            ),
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

        The approval gate answers its approvals. A hidden Turn is marked in its
        blocks' ``meta`` for the projection to hide. ``model`` gives the
        settings a model switch writes.
        """
        from vibe.app_server._target_session_errors import (
            target_refusals,
            target_stream_gaps,
        )

        return cls(
            session,
            None,
            transport=transport,
            refusals=partial(target_refusals, session.session_id),
            stream_gaps=target_stream_gaps,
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

    async def start_turn(
        self, params: TurnStartParams, *, content_meta: JsonObject | None = None
    ) -> CommandResult[StartedTurn]:
        if content_meta is not None and not self._on_target:
            return turn_started(
                await self._session.start_turn(params, content_meta=content_meta)
            )
        if params.user_display_content is not None or (
            params.injected and not self._on_target
        ):
            # The API's Turn start has no field for Vibe display content.
            return turn_started(await self._session.start_turn(params))
        message = api_blocks(params.message)
        extra_meta: JsonObject = {}
        if params.injected:
            extra_meta[INJECTED] = True
        if content_meta:
            extra_meta.update(content_meta)
        if extra_meta:
            message = _with_block_meta(message, extra_meta)
        await self.ensure_open()
        async with self.refusals(self._active_turn_id):
            response = await self.transport.request(
                "app_server/session/turn/start",
                ApiTurnStartParams(
                    idempotency_key=params.idempotency_key,
                    session_id=params.session_id,
                    message_entry_id=params.client_user_message_id,
                    message=message,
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
            )
        )

    async def steer_turn(
        self, params: TurnSteerParams, *, content_meta: JsonObject | None = None
    ) -> CommandResult[Accepted]:
        if content_meta is not None and not self._on_target:
            return accepted(
                await self._session.steer_turn(params, content_meta=content_meta)
            )
        if params.user_display_content is not None:
            # The API's steer has no field for Vibe display content.
            return accepted(await self._session.steer_turn(params))
        message = api_blocks(params.message)
        if content_meta:
            message = _with_block_meta(message, content_meta)
        await self.ensure_open()
        async with self.refusals(self._active_turn_id):
            await self.transport.request(
                "app_server/session/turn/steer",
                ApiTurnSteerParams(
                    idempotency_key=params.idempotency_key,
                    session_id=params.session_id,
                    expected_turn_id=params.expected_turn_id,
                    message_entry_id=params.client_user_message_id,
                    message=message,
                ),
                ApiTurnSteerResponse,
            )
        return _ACCEPTED

    async def interrupt_turn(
        self, params: TurnInterruptParams, *, reason: str | None = None
    ) -> CommandResult[Accepted]:
        self._require_known_session(params.session_id)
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
        self._require_known_session(params.session_id)
        await self.ensure_open()
        async with self.refusals(self._active_turn_id):
            await self.transport.request(
                "app_server/session/callback/result",
                ApiCallbackResultParams.model_validate({
                    "sessionId": params.session_id,
                    "result": params.result.model_dump(mode="json", by_alias=True),
                }),
                ApiCallbackResultResponse,
            )
        return _ACCEPTED

    async def answer_question(
        self, params: CallbackResultParams, callback_id: str
    ) -> CommandResult[Accepted]:
        """Answer a question to the user, the ``client_tool`` callback
        ``callback_id``, with the client's answer in ``params``.
        """
        self._require_known_session(params.session_id)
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
            except SessionConfigRejectedError:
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

        def with_model(current: AgentConfig) -> AgentConfig:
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
        them, for example for a model of another provider, and
        ``HarnessTurnConflictError`` while a Turn runs, which parks the pick.
        """
        if write is None:
            return
        async with self.refusals(self._active_turn_id):
            await self._config.update(
                partial(_with_target_model, write=write),
                admission=self._target_admission,
            )

    async def write_tools(self, tools: Sequence[ToolDefinition]) -> None:
        """Make ``tools`` the Session's ``AgentConfig.tools``.

        The app server is the only client that declares tools on its Sessions,
        so it owns the whole list: a group an earlier process declared and this
        one no longer provides (an agent socket's, a client plugin's) is
        dropped. Raises the runtime's refusal: ``SessionTurnConflictError``
        while a Turn runs, or ``SessionConfigRejectedError`` for tools it
        cannot offer.
        """
        await self.ensure_open()
        written = list(tools)
        try:
            await self._config.update(
                lambda current: current.model_copy(update={"tools": written})
            )
        except HarnessTurnConflictError as exc:
            # The local runtime refuses it as its own Turn conflict.
            raise SessionTurnConflictError(str(exc)) from exc

    async def move_to(self, workdir: str, config: SessionConfig) -> None:
        """Move the Session to ``workdir``, on the ``config`` built there.

        A ``config/write`` that changes ``workdir`` is a move on the target
        runtime. The same write carries the folder's instructions and the
        model ``config`` runs, written as ``write_target_model`` writes it, as
        a local move pushes its whole configuration; the rest, the permission
        policy included, stays. A Session saved without its folder cannot move.
        """
        await self.ensure_open()
        target_model = self._target_model

        def moved(current: AgentConfig) -> AgentConfig:
            if current.workdir is None:
                target_unsupported("Moving a Session saved without its folder")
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

    async def answer_client_tool(
        self, session_id: str, result: ApiCallbackResult
    ) -> None:
        """Answer a ``client_tool`` callback of this Session or of one of its subagents.

        Raises ``SessionCallbackSettledError`` when the callback already closed,
        for example because its Turn was interrupted.
        """
        self._require_known_session(session_id)
        await self.ensure_open()
        await self.transport.request(
            "app_server/session/callback/result",
            ApiCallbackResultParams(session_id=session_id, result=result),
            ApiCallbackResultResponse,
        )

    def _require_known_session(self, session_id: str) -> None:
        """Refuse a Session that is neither this one nor one of its subagents."""
        root_id = self._session.session_id
        if session_id == root_id:
            return
        if self._children is None or not self._children.references_child(
            root_id, session_id
        ):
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


def _with_target_model(current: AgentConfig, *, write: TargetModelWrite) -> AgentConfig:
    """``current`` with the model fields ``write`` builds for it.

    ``fields`` name the models and their settings; the provider's type,
    endpoint and credential variable stay the Session's own, which the target
    refuses to change (``immutable_field``).
    """
    running = {
        "completion": current.completion,
        "compaction_completion": current.compaction_completion or current.completion,
    }
    fields = write(current.completion)
    update: dict[str, object] = {}
    for name, written in fields.items():
        if name not in running:
            update[name] = written
            continue
        update[name] = {
            **{
                key: value
                for key, value in cast(dict[str, JsonValue], written).items()
                if not _is_kept_by_switch(key, _TARGET_MODEL_SETTINGS)
            },
            **_kept_by_switch(running[name], _TARGET_MODEL_SETTINGS),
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
    pushes them to it, on either path. The classifier model and pricing stay
    fixed: they configure a utility completion, not the active model being
    switched. Only a resident Session gets here (``ephemeral`` is checked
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
    dumped["capabilities"].pop("hook_bindings", None)
    dumped["capabilities"].pop("tool_groups", None)
    dumped["settings"]["context"].pop("model_facts", None)
    dumped["settings"]["context"].pop("compaction_model_input_modalities", None)
    return dumped


_TARGET_MODEL_SETTINGS = COMPLETION_FIELDS_APPLIED | {"thinking"}
"""The ``completion`` keys a target Session's model switch writes: the local
runtime's, and Anthropic's thinking level, which the target also applies."""


def _is_kept_by_switch(
    key: str, applied: frozenset[str] = COMPLETION_FIELDS_APPLIED
) -> bool:
    """Whether a model switch keeps the running Session's ``completion`` ``key``.

    The provider type, endpoint and credential variable are the Session's, not
    the model's: the runtime refuses to change them.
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


def api_blocks(message: Sequence[VibeContentBlock]) -> list[ContentBlock]:
    """Vibe's message blocks in Session API form."""
    return [_api_block(block) for block in message]


def _with_block_meta(
    blocks: list[ContentBlock], additions: JsonObject
) -> list[ContentBlock]:
    return [
        block.model_copy(update={"meta": {**(block.meta or {}), **additions}})
        if isinstance(
            block,
            (
                TextContentBlock,
                ImageContentBlock,
                ResourceLinkContentBlock,
                EmbeddedResourceContentBlock,
            ),
        )
        else block
        for block in blocks
    ]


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


__all__ = [
    "RequestTransport",
    "SessionApiCommands",
    "SessionEventGapError",
    "StreamGapTranslation",
    "TargetModelWrite",
    "api_blocks",
    "delete_session",
    "rename_session",
]
