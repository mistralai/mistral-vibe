"""One Harness Session lifecycle and Session Protocol operations."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from dataclasses import asdict, dataclass, replace
import json
import logging
from pathlib import Path
import secrets
import time
from typing import Any, Literal, Never, cast
from urllib.parse import urlparse

from pydantic import JsonValue, ValidationError

from mistralai_vibe_local_harness import HarnessSession
from mistralai_vibe_local_harness.protocol import (
    RustBlobResourceContents,
    RustContentBlock,
    RustContextInputEvent,
    RustContextMessageEvent,
    RustEmbeddedResourceContentBlock,
    RustFailTurnEvent,
    RustHarnessCapabilitySet,
    RustHarnessConfig,
    RustHarnessHookBinding,
    RustHookSkip,
    RustHookToolCall,
    RustImageContentBlock,
    RustMessage,
    RustPluginContextDefinition,
    RustProtocolError,
    RustProvidedToolCall,
    RustProvidedToolCallAction,
    RustResourceLinkContentBlock,
    RustRuntimeBuiltinToolCallAction,
    RustTextContentBlock,
    RustTextResourceContents,
    RustToolGroupDefinition,
    RustToolKeysHookSelector,
    RustToolSucceededEvent,
    RustToolSuccessResult,
    RustUserMessageEvent,
)
from mistralai_vibe_local_harness.session_protocol import (
    BackgroundProcessOutputRead,
    BackgroundProcessOutputResult,
    BackgroundProcessStopResult,
    BlockedSessionStatus,
    ContentBlock as SessionContentBlock,
    EmbeddedResourceContentBlock as SessionEmbeddedResourceContentBlock,
    Event as SessionEvent,
    FailedPublicTurn,
    FailedSessionStatus,
    HostEffectRecord,
    IdleSessionStatus,
    ImageContentBlock as SessionImageContentBlock,
    InProgressPublicTurn,
    InterruptedPublicTurn,
    JsonObject,
    LatestPublicHistoryPage,
    PluginInfo,
    PublicError,
    PublicRetryState,
    PublicSession,
    PublicSessionState,
    ResourceLinkContentBlock as SessionResourceLinkContentBlock,
    RunningSessionStatus,
    SessionReadParams,
    SessionReadResult,
    SessionSnapshot,
    TextContentBlock as SessionTextContentBlock,
    TitleSource,
    TurnEnqueueParams,
    TurnEnqueueResponse,
    TurnInputEntry,
    TurnQueue,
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
    TurnQueueUpdatedEvent,
)
from mistralai_vibe_local_harness.vibe import _sandbox_helper
from mistralai_vibe_local_harness.vibe._cancellation import finish_despite_cancellation
from mistralai_vibe_local_harness.vibe._connector_models import (
    ConnectorRouteSnapshot,
    ResolvedConnectorCatalog,
    ResolvedConnectorSelection,
)
from mistralai_vibe_local_harness.vibe._connector_runtime import ConnectorRuntime
from mistralai_vibe_local_harness.vibe._declared_tools import (
    DECLARED_TOOLS_LEFT_OUT,
    ClientToolsRejectedError,
    SessionClientTools,
    _no_names,
    plugin_clash_message,
    plugin_clashes,
)
from mistralai_vibe_local_harness.vibe._deferred_turn import (
    DeferredTurnPreparation,
    DeferredTurnPreparationContext,
    DeferredTurnPreparationError,
    DeferredTurnStartParams,
    DeferredTurnStartResult,
    PublicHistoryEntry,
    TurnStartRequest,
)
from mistralai_vibe_local_harness.vibe._errors import (
    HarnessCallbackClosedError,
    HarnessCallbackConflictError,
    HarnessCallbackNotFoundError,
    HarnessCallbackRejectedError,
    HarnessCommandConflictError,
    HarnessConfigurationRejectedError,
    HarnessContextCompactionError,
    HarnessNotImplementedError,
    HarnessSessionBusyError,
    HarnessStaleTurnError,
    HarnessTurnConflictError,
    HarnessTurnQueueEditConflictError,
    HarnessTurnQueueIdempotencyConflictError,
    HarnessTurnQueueItemNotFoundError,
    HarnessTurnQueuePendingError,
)
from mistralai_vibe_local_harness.vibe._fact_recorder import (
    NO_FACTS,
    FactRecorder,
    fact_recorder,
)
from mistralai_vibe_local_harness.vibe._file_images import file_image_content_block
from mistralai_vibe_local_harness.vibe._history import (
    Scope,
    appended_history,
    history_copy,
    history_window,
    map_entries,
)
from mistralai_vibe_local_harness.vibe._local_actions import (
    ApprovalAnswer,
    ApprovalDenial,
    ApprovalGate,
    ApprovalGrant,
    HookConfiguration,
    HookHandlers,
    _LocalActionState,
    foreign_binding_ids,
    gated_tool_name,
    streams_provisional_content,
    streams_tool_output,
)
from mistralai_vibe_local_harness.vibe._mcp_apps import MCPAppToolDenied
from mistralai_vibe_local_harness.vibe._mcp_models import (
    MCPCallAdmit,
    MCPNormalizedResult,
    MCPReadAdmit,
    MCPRouteSnapshot,
    MCPToolDescriptor,
    ResolvedMCPCatalog,
)
from mistralai_vibe_local_harness.vibe._mcp_runtime import MCPRuntime
from mistralai_vibe_local_harness.vibe._paths import file_uri_to_path
from mistralai_vibe_local_harness.vibe._projection import (
    INJECTED_META_KEY,
    LOOP_INSTRUCTIONS_META_KEY,
    OMIT_FROM_CUT_META_KEY,
    content_is_injected,
    effect_entry_id,
    first_user_message_preview,
    is_loop_command,
    is_loop_instructions,
    public_context_input_entry,
    public_message_entry,
    published_state,
    renamed_session_state,
    state_updated_event,
)
from mistralai_vibe_local_harness.vibe._request_origin import (
    INPUT_ID_META_KEY,
    RequestInForce,
)
from mistralai_vibe_local_harness.vibe._runtime import (
    ContextCompactionFailure,
    DurableSessionRuntime,
    RecoveredTurn,
    is_image_block,
)
from mistralai_vibe_local_harness.vibe._runtime_config import (
    ImageLimitRefusal,
    ImageLimitRefusalSink,
    LocalRuntimeAdapterConfig,
    ProviderRetry,
    SessionConfig,
    SessionWorkspace,
    with_agent_operations_of,
    with_idle_start_guidance,
)
from mistralai_vibe_local_harness.vibe._session_events import (
    CompactionEvents,
    SessionEventSubscriptions,
)
from mistralai_vibe_local_harness.vibe._shown_context import (
    SESSION_API_CONTEXT_META_KEY,
)
from mistralai_vibe_local_harness.vibe._storage import (
    HeldGeneration,
    PluginLockV1,
    RuntimeStateV3,
    SessionLease,
    SessionMetadataV1,
    SessionPin,
    SubagentSessionIdentity,
)
from mistralai_vibe_local_harness.vibe._subagents._configuration import (
    ResolvedSubagentConfiguration,
)
from mistralai_vibe_local_harness.vibe._subagents._host import (
    ResolvedChildSessionBinding,
)
from mistralai_vibe_local_harness.vibe._subagents._models import (
    ChildCommandResult,
    ChildGenerationRef,
    CloseRunningTarget,
    InterruptTarget,
    ParentOriginatedChildCommandReceipt,
    SendStartTarget,
    SendSteerTarget,
    SpawnTarget,
)
from mistralai_vibe_local_harness.vibe._subagents._operations import has_unsettled_child
from mistralai_vibe_local_harness.vibe._turn_queue import (
    PreparedTurnEntry,
    QueuedTurnRecord,
    SessionTurnQueue,
)
from mistralai_vibe_local_harness.vibe.plugins import (
    SessionPluginBinding,
    SessionPluginProvider,
    empty_plugin_binding,
)

logger = logging.getLogger(__name__)

_MAX_IMAGE_BYTES = _sandbox_helper.MAX_IMAGE_BYTES

# A turn's start reaches the Core after its task is scheduled, so an interrupt
# can arrive while the Core is still idle and reject it with invalid_state.
# Wait this long for the Core to accept the turn before interrupting; a start
# that never applies falls through and the interrupt reports the rejection.
_INTERRUPT_WAIT_FOR_CORE_TURN_SECONDS = 5.0

# A session no client ever subscribes to or observes still publishes notices;
# hold only this many for a subscriber or an observer that may never come.
_NOTICES_HELD_BEFORE_SUBSCRIBER = 16

# A move waits this long for an ended turn to finish writing itself down; one
# whose settlement stalls (a slow disk, a stuck journal fold) is reported busy.
_ENDED_TURN_SETTLE_SECONDS = 5.0


@dataclass(frozen=True, slots=True)
class _EncodedImageFile:
    data: str
    size: int


@dataclass(frozen=True, slots=True)
class _QueuedTurnEditSaveReceipt:
    edit_id: str
    params: TurnQueueEditSaveParams
    queue_item_id: str


@dataclass(frozen=True, slots=True)
class HarnessSessionSubscription:
    """A complete snapshot plus the events committed after its watermark."""

    snapshot: SessionSnapshot
    events: AsyncIterator[JsonObject]


class UnifiedHarnessSessionBackend:  # noqa: PLR0904 - implements app-server session procedures
    def __init__(  # noqa: PLR0913, PLR0915 - explicit session dependencies
        self,
        session_id: str,
        created_at: int,
        *,
        workspace: SessionWorkspace | None = None,
        cwd: str | None = None,
        on_reconfigure_subagents: Callable[[LocalRuntimeAdapterConfig], Awaitable[None]]
        | None = None,
        state: PublicSessionState | None = None,
        watermark: int = 0,
        lease: SessionLease | None = None,
        runtime: DurableSessionRuntime | None = None,
        mcp_runtime: MCPRuntime | None = None,
        connector_runtime: ConnectorRuntime | None = None,
        on_shutdown: Callable[[str], None] | None = None,
        on_work_state_changed: Callable[[str], Awaitable[None] | None] | None = None,
        image_source_roots: tuple[Path, ...] | None = None,
        attachments_root: Path | None = None,
        discard_on_shutdown: Callable[[str], None] | None = None,
        promote_on_start: Callable[[SessionPluginBinding], DurableSessionRuntime]
        | None = None,
        initialize_subagents_on_promote: (
            Callable[[DurableSessionRuntime], Awaitable[None]] | None
        ) = None,
        pending_plugin_binding: SessionPluginBinding | None = None,
        plugin_provider: SessionPluginProvider | None = None,
        session_metadata: SessionMetadataV1 | None = None,
        action_adapter: _LocalActionState | None = None,
        adapter_config: LocalRuntimeAdapterConfig | None = None,
        core_config: RustHarnessConfig | None = None,
        foreign_hook_handlers: HookHandlers | None = None,
        release_plugins: Callable[[], Awaitable[None]] | None = None,
        read_plugin_info: Callable[[], Awaitable[PluginInfo]] | None = None,
        client_tools: SessionClientTools | None = None,
    ) -> None:
        self._session_id = session_id
        self._created_at = created_at
        # The tools a Session API client declared; the Host routes their calls here,
        # and their callbacks are published on this Session's stream.
        self._client_tools = client_tools or SessionClientTools(session_id)
        self._client_tools.sink = self._publish_event
        if workspace is None:
            workspace = (
                adapter_config.workspace
                if adapter_config is not None
                else SessionWorkspace()
            )
            if cwd is not None:
                workspace = workspace.moved_to(cwd)
            if image_source_roots is not None:
                workspace = SessionWorkspace(
                    cwd=workspace.cwd,
                    roots=image_source_roots,
                    path_space=workspace.path_space,
                )
        # Folders a client attaching mid-turn widened the Session with: kept
        # in memory only, as the client names them again on every open.
        self._widened_roots: tuple[Path, ...] = ()
        self._workspace = workspace
        if adapter_config is not None:
            adapter_config = adapter_config.with_workspace(workspace)
        self._on_reconfigure_subagents = on_reconfigure_subagents
        self._action_adapter = action_adapter
        self._staged_workspace: SessionWorkspace | None = None
        self._subagent_reconfigure_lock = asyncio.Lock()
        self._on_workspace_moved: (
            Callable[[SessionWorkspace], Awaitable[None]] | None
        ) = None
        self._on_workspace_move_dropped: Callable[[], Awaitable[None]] | None = None
        self._keep_widened: Callable[[Path], bool] | None = None
        if self._action_adapter is not None:
            adapter_config = adapter_config or LocalRuntimeAdapterConfig(
                workspace=workspace
            )
            self._action_adapter.configure(adapter_config)
            self._action_adapter.bind_before_model_step(self._settle_workspace_move)
            self._action_adapter.bind_pending_model_input(self._pending_model_input)
        # Kept apart from the merged set inside ``action_adapter``: a child Session
        # inherits this Session's ``hook_bindings``, so it has to re-merge the same
        # foreign handlers against the Host's own builtins (see
        # ``UnifiedHarnessSessionBackendHost.create_or_restore_child``).
        self._foreign_hook_handlers = foreign_hook_handlers or HookHandlers()
        # Session-owned and config-independent: the attachments directory has to
        # survive every adapter configuration update and remain an additional
        # readable image root.
        self._attachments_root = (
            attachments_root.expanduser().resolve()
            if attachments_root is not None
            else None
        )
        self._turn_queue = SessionTurnQueue()
        self._state = state or PublicSessionState(
            session=PublicSession(
                id=session_id,
                status=IdleSessionStatus(),
                created_at=created_at,
                updated_at=created_at,
            ),
            turn_queue=self._turn_queue.state,
        )
        self._watermark = watermark
        self._local_terminal_state_watermark: int | None = None
        # The failed turn clients have already been shown. Core and this
        # backend can each publish it, and whichever is first is the one later
        # events reuse so the turn does not appear to end twice.
        self._published_failed_turn: JsonObject | None = None
        self._event_id = watermark
        self._retrying: PublicRetryState | None = None
        self._lease = lease
        self._runtime = runtime
        # The Session API recorder of a Session not saved yet. Its Runtime takes
        # this same object on promotion, so the view a Session API client reads
        # never changes owner. A restored Session uses its Runtime's.
        self._unpromoted_facts = (
            fact_recorder(
                enabled=adapter_config is not None and adapter_config.session_api,
                saved=None,
            )
            if runtime is None
            else None
        )
        # Reads and events share this Runtime-refreshed public projection. Reading
        # the durable process store for every session snapshot adds filesystem I/O
        # even when no process changed.
        self._background_processes_snapshot = tuple(
            runtime.background_processes
            if runtime is not None
            else self._state.background_processes
        )
        self._mcp_runtime = mcp_runtime
        self._connector_runtime = connector_runtime
        self._pending_core_config = core_config if runtime is None else None
        self._pending_adapter_config: LocalRuntimeAdapterConfig | None = None
        self._on_shutdown = on_shutdown
        self._on_work_state_changed = on_work_state_changed
        self._discard_on_shutdown = discard_on_shutdown
        self._promote_on_start = promote_on_start
        self._initialize_subagents_on_promote = initialize_subagents_on_promote
        self._pending_plugin_binding = pending_plugin_binding
        self._plugin_provider = plugin_provider
        self._session_metadata = session_metadata
        self._release_plugins = release_plugins
        self._read_plugin_info = read_plugin_info
        self._closed = False
        # App Server requests run concurrently. Keep direct-turn admission,
        # queue mutation, promotion, and lazy Runtime creation in one sequence.
        self._command_lock = asyncio.Lock()
        self._workspace_lock = asyncio.Lock()
        self._callback_lock = asyncio.Lock()
        # Turn starts, and callers changing what a Turn's Runtime is built from
        # (``turn_start_boundary``), take it before the lifecycle lock, so
        # neither waits behind interrupts and other lifecycle work.
        self._turn_start_lock = asyncio.Lock()
        # Turn starts waiting for or holding that lock, a boundary not counted.
        self._turn_starts_under_way = 0
        self._promotion_conflict_id: str | None = None
        # The turn this session reserved, held until Core accepts it or it ends.
        self._reserved_turn_id: str | None = None
        self._reserved_turn_started_at: int | None = None
        self._reserved_turn_task: asyncio.Task[None] | None = None
        self._reserved_turn_settled = asyncio.Event()
        self._reserved_turn_settled.set()
        self._active_queue_item_id: str | None = None
        self._active_turn_task: asyncio.Task[None] | None = None
        self._restored_turn = False
        # The turn a stopped process left, kept for the owner who left it.
        self._held_turn_id: str | None = None
        self._end_held_turn: Callable[[], Awaitable[bool]] | None = None
        self._ended_left_turn = False
        # Serializes carrying a held turn on with ending it.
        self._left_turn_lock = asyncio.Lock()
        # The owner's resume that took a held turn on, until it has started it.
        self._carrying_on: asyncio.Future[None] | None = None
        self._carrying_on_turn_id: str | None = None
        # The turn a restart left that this session carried on: the only one a
        # later stop of the left turn may end.
        self._carried_on_turn_id: str | None = None
        self._carried_on_child_turn_ids: frozenset[str] = frozenset()
        # What the bind that restored a running child left to run once it settles.
        self._restored_once_idle: Callable[[], Awaitable[None]] | None = None
        self._turn_tasks: set[asyncio.Task[None]] = set()
        self._turn_task_ids: dict[asyncio.Task[None], str] = {}
        self._settling_turn_tasks: set[asyncio.Task[None]] = set()
        self._queue_drain_task: asyncio.Task[None] | None = None
        # Starts of a Turn for input the Runtime admitted while idle.
        self._idle_turn_start_tasks: set[asyncio.Task[None]] = set()
        self._off_loop_work: set[asyncio.Task[Any]] = set()
        self._waiting_turn_steer_task: asyncio.Task[None] | None = None
        self._on_waiting_turn_steered: Callable[[], None] | None = None
        self._model_wait_wake_source: Callable[[], bool] | None = None
        self._image_limit_refusal_sink: ImageLimitRefusalSink | None = None
        self._turn_queue_edit_save_receipts: dict[str, _QueuedTurnEditSaveReceipt] = {}
        self._settle_configuration: Callable[[], Awaitable[None]] | None = None
        self._after_recovery: Callable[[], Awaitable[None]] | None = None
        self._recovered_turn_task: asyncio.Task[None] | None = None
        self._recovery_settlement: asyncio.Future[None] | None = None
        # Every turn whose end the queue already reacted to. One turn can be
        # reported ended twice, and a stranded turn's failure lands late, after
        # later turns ended.
        self._queue_terminal_turn_ids: set[str] = set()
        # Injected turns started past a paused queue: completing one resumes it.
        self._queue_resuming_turn_ids: set[str] = set()
        # Those of them during which the client resumed the queue: the release
        # survives the turn's failure. A subset of the set above.
        self._queue_released_turn_ids: set[str] = set()
        self._turn_terminal_events: dict[str, asyncio.Event] = {}
        # Resolved once Core accepts a scheduled turn, or once its task ends.
        self._turn_admissions: dict[str, asyncio.Future[None]] = {}
        self._adapter_config = adapter_config
        # What the transcript reflects. A resumed session reopens on the model it
        # was left on, which must not read as a change.
        self._active_model = (
            None if adapter_config is None else adapter_config.active_model.model
        )
        self._active_agent = (
            None if adapter_config is None else adapter_config.active_agent
        )
        self._approval_waiters: dict[str, asyncio.Future[ApprovalAnswer]] = {}
        self._user_input_waiters: dict[str, asyncio.Future[tuple[bool, JsonValue]]] = {}
        self._open_callbacks: dict[str, JsonObject] = {}
        self._callback_results: dict[str, JsonValue] = {}
        self._closed_callback_ids: set[str] = set()
        # The last Turn whose approvals were closed by an interrupt. A call of
        # that Turn still waiting to ask is refused instead of opening a prompt
        # nothing would close. Turn IDs are unique, so one slot is enough.
        self._approvals_closed_turn_id: str | None = None
        self._event_subscriptions = SessionEventSubscriptions()
        self._event_observers: dict[str, Callable[[JsonObject], None]] = {}
        # Observers that leave held notices for a reader that can place them.
        self._notice_blind_observers: set[str] = set()
        self._execution_metadata: dict[
            str, tuple[str | None, int | None, int | None]
        ] = {}
        if isinstance(runtime, DurableSessionRuntime):
            self._execution_metadata = runtime._execution_metadata
            runtime._execution_capture_enabled = (
                adapter_config is not None
                and adapter_config.session_api
                and isinstance(runtime.identity, SubagentSessionIdentity)
            )
            if self._action_adapter is not None and runtime._execution_capture_enabled:
                self._action_adapter._model_execution_sink = (
                    runtime._capture_execution_model
                )
        if runtime is not None:
            runtime.configure_work_state_callback(self._notify_work_state_changed)
            runtime.configure_idle_turn_starter(self._schedule_idle_turn)
            runtime.configure_model_wait_wake_source(self._model_wait_woken_elsewhere)
        self._compaction: CompactionEvents | None = None
        # Set, then replaced, each time a compaction takes the command lock.
        self._compaction_started = asyncio.Event()
        # A notice published before any client subscribed or observed, such as
        # one naming the tools an integration left out at start, waits for the
        # first subscriber or observer; ``None`` once one has come.
        self._notices_before_subscriber: list[JsonObject] | None = []

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def parent_session_id(self) -> str | None:
        return self._state.session.parent_session_id

    @property
    def public_session(self) -> PublicSession:
        """The Session as ``read`` reports it, from memory: no store, no history."""
        state, _watermark = self._current_state_and_watermark()
        return self._session_with_open_callbacks(state.session)

    @property
    def cwd(self) -> str:
        return str(self._workspace.cwd)

    @property
    def workspace(self) -> SessionWorkspace:
        return self._workspace

    @property
    def foreign_hook_handlers(self) -> HookHandlers:
        return self._foreign_hook_handlers

    @property
    def _is_subagent(self) -> bool:
        if self._runtime is not None:
            return isinstance(self._runtime.identity, SubagentSessionIdentity)
        return (
            self._session_metadata is not None
            and self._session_metadata.subagent_spawn_key is not None
        )

    def _hook_bindings(self) -> list[RustHarnessHookBinding]:
        """The hook bindings this session was started or last resumed with."""
        if self._session_metadata is not None:
            return list(self._session_metadata.hook_bindings)
        if self._runtime is not None:
            return list(self._runtime.runtime_state.session_metadata.hook_bindings)
        return []

    @property
    def started_by_session_id(self) -> str | None:
        if self._session_metadata is not None:
            return self._session_metadata.started_by_session_id
        if self._runtime is not None:
            return self._runtime.runtime_state.session_metadata.started_by_session_id
        return None

    def pin(self, pin: SessionPin) -> str | None:
        """The value stored for a session pin (see ``SessionPin``)."""
        if self._session_metadata is not None:
            return self._session_metadata.pin(pin)
        if self._runtime is not None:
            return self._runtime.runtime_state.session_metadata.pin(pin)
        return None

    async def persist_pin(self, pin: SessionPin, value: str) -> bool:
        """Store a changed session pin value and report whether storage was updated."""
        async with self._lifecycle_lock:
            if self.pin(pin) == value:
                return False
            if self._session_metadata is not None:
                # Promotion closes over this object, so mutate it in place.
                setattr(self._session_metadata, pin.value, value)
            runtime = self._runtime
            if runtime is None:
                return True

            def update(state: RuntimeStateV3) -> RuntimeStateV3:
                metadata = state.session_metadata.model_copy(update={pin.value: value})
                return state.model_copy(update={"session_metadata": metadata})

            await runtime.update_runtime_state(update)
            return True

    async def _persist_workspace_locked(self) -> bool:
        cwd = str(self._workspace.cwd)
        metadata_changed = (
            self._session_metadata is not None and self._session_metadata.cwd != cwd
        )
        runtime = self._runtime
        runtime_changed = False
        if runtime is not None and runtime.runtime_state.session_metadata.cwd != cwd:
            runtime_changed = True

            def update(state: RuntimeStateV3) -> RuntimeStateV3:
                metadata = state.session_metadata.model_copy(update={"cwd": cwd})
                return state.model_copy(update={"session_metadata": metadata})

            await runtime.update_runtime_state(update)
        if self._session_metadata is not None:
            self._session_metadata.cwd = cwd
        return metadata_changed or runtime_changed

    @property
    def turn_queue(self) -> TurnQueue:
        return self._turn_queue.state

    @property
    def ephemeral(self) -> bool:
        return self._discard_on_shutdown is not None

    @property
    def facts(self) -> FactRecorder:
        """The Session's Session API recorder, shared with its Runtime."""
        runtime = self._runtime
        if runtime is not None:
            return runtime.facts
        # A closed restored Session has neither.
        return self._unpromoted_facts or NO_FACTS

    @property
    def core_config(self) -> RustHarnessConfig | None:
        if self._runtime is not None:
            return self._runtime.config
        return self._pending_core_config

    async def save_session_api_facts(self) -> None:
        if self._runtime is not None:
            await self._runtime.save_session_api_facts()

    def _unsaved_fork_identity(self) -> tuple[SessionMetadataV1, PluginLockV1] | None:
        """In-memory identity for a live session that has not been persisted yet."""
        if not self.ephemeral or self._session_metadata is None:
            return None
        binding = self._pending_plugin_binding or empty_plugin_binding()
        return self._session_metadata, binding.lock

    async def read_plugin_lock(self) -> PluginLockV1:
        """The lock in force, live or pending, for a caller carrying it forward.

        History/clear hands this to ``Host.start`` so the replacement session
        restores the recorded environment instead of re-pinning. The pending
        binding counts: an unpromoted ephemeral session has bound plugins but
        no persisted runtime state yet.
        """
        async with self._lifecycle_lock:
            if self._runtime is not None:
                return self._runtime.runtime_state.plugin_lock
            binding = self._pending_plugin_binding or empty_plugin_binding()
            return binding.lock

    @property
    def ended_left_turn(self) -> bool:
        """Whether the resume that returned this root ended, as interrupted,
        a turn a stopped process left in its tree instead of carrying it on.
        Each resume returns its own attachment, which answers for that resume
        only; a stop ends a held turn without setting it.
        """
        return self._ended_left_turn

    @property
    def active_turn_id(self) -> str | None:
        """The turn Core is running, else one reserved for execution.

        Core owns the turn lifecycle and a turn outlives the task that started it,
        so a finished task never means a finished turn.
        """
        active = self._running_or_scheduled_turn_id()
        if active is not None:
            return active
        if self._active_turn_task is not None:
            return None
        return self._reserved_turn_id

    def _running_or_scheduled_turn_id(self) -> str | None:
        runtime = self._runtime
        if runtime is not None:
            accepted = runtime.inspection.active_turn_id
            if accepted is not None and accepted != runtime.stranded_turn_id:
                return accepted
        scheduled = self._active_turn_task
        if scheduled is None or scheduled.done():
            return None
        return self._reserved_turn_id

    @property
    def turn_waits(self) -> bool:
        """A queued turn would wait: a turn runs or is reserved, or others are
        queued ahead of it.
        """
        return (
            self.active_turn_id is not None
            or self._reserved_turn_id is not None
            or bool(self._turn_queue)
        )

    @property
    def has_turn_work(self) -> bool:
        """A turn runs, is reserved or queued, or is still settling: its task
        or the queue drain. A background process is not turn work, nor a turn
        kept for another owner.
        """
        if self._held_turn_id is not None:
            return False
        if self.active_turn_id is not None or self._reserved_turn_id is not None:
            return True
        if self._turn_queue:
            return True
        if self._queue_drain_task is not None and not self._queue_drain_task.done():
            return True
        return any(not task.done() for task in self._turn_tasks)

    @property
    def has_subagent_turn_work(self) -> bool:
        """A subagent's turn has not settled, even one a resume has yet to
        reopen. None while this session keeps a turn for another owner: its
        subagents run only under that owner's resume of it, not here.
        """
        if self._held_turn_id is not None or self._runtime is None:
            return False
        subagents = self._runtime.runtime_state.subagents
        return subagents is not None and has_unsettled_child(subagents)

    @property
    def held_child_states(self) -> dict[str, str] | None:
        """The state of each child the root's state records, by child session
        id, from memory: None when only a store read can tell. Retired
        children are only in the closed-subagent log, so they are left out.
        """
        runtime = self._runtime
        state = None if runtime is None else runtime.held_runtime_state
        if state is None or state.subagents is None:
            return None
        return {
            child.child_session_id: child.state.type
            for child in state.subagents.children.values()
        }

    @property
    def has_active_work(self) -> bool:
        """Turn work, a durable failure still owed, or a background process."""
        if self.has_turn_work:
            return True
        runtime = self._runtime
        # A stranded turn is omitted from active_turn_id so another turn can be
        # admitted. Its failure record can land while action results and the
        # command receipt are still owed, and those ids live only in memory.
        # Idle eviction must not drop the session and lose them.
        return runtime is not None and (
            runtime.has_unsettled_failure or runtime.has_active_process_work
        )

    def configure_turn_settlement(self, settle: Callable[[], Awaitable[None]]) -> None:
        """Register what the Host must apply before any turn opens."""
        self._settle_configuration = settle

    def configure_waiting_turn_steer(self, steered: Callable[[], None]) -> None:
        """Register what runs once queued user input joined a Turn that only waits."""
        self._on_waiting_turn_steered = steered

    def configure_model_wait_wake_source(self, source: Callable[[], bool]) -> None:
        """Register whether something outside this Session, such as another
        Session that owes it a reply, can still end a model wait.
        """
        self._model_wait_wake_source = source

    def configure_image_limit_refusal(self, sink: ImageLimitRefusalSink) -> None:
        """Register what hears the route's image limit when it refuses an agent
        request of this Session for holding more images than it takes.

        The Host owns the Session's configuration, so it lowers the limit: the
        refused Turn fails, and the next one runs under the lower limit.
        """
        self._image_limit_refusal_sink = sink

    def _report_image_limit_refusal(self, refusal: ImageLimitRefusal) -> None:
        sink = self._image_limit_refusal_sink
        if sink is not None:
            sink(refusal)

    def _model_wait_woken_elsewhere(self) -> bool:
        source = self._model_wait_wake_source
        return source is not None and source()

    def _configure_work_state_callback(
        self, callback: Callable[[str], Awaitable[None] | None]
    ) -> None:
        self._on_work_state_changed = callback
        if self._runtime is not None:
            self._runtime.configure_work_state_callback(self._notify_work_state_changed)

    @property
    def adapter_config(self) -> LocalRuntimeAdapterConfig | None:
        """The last configuration applied, which promotion resolves against."""
        return self._adapter_config

    @property
    def client_tools(self) -> SessionClientTools:
        """The tools a Session API client declared for this Session."""
        return self._client_tools

    async def _declare_client_tools_locked(
        self,
        declared: tuple[RustToolGroupDefinition, ...],
        *,
        pending_core: RustHarnessConfig | None = None,
    ) -> None:
        """Replace the declared groups; ``pending_core`` is the Core configuration
        an unpromoted Session is about to hold, when it is not the current one.
        """
        if declared == self._client_tools.groups:
            return
        runtime = self._runtime
        core = runtime.config if runtime is not None else pending_core
        core = core or self._pending_core_config
        bound_plugins = (
            self._with_pending_plugins(core).plugins if core is not None else []
        )
        # Only a namespace the Session does not declare yet is a new claim: one
        # it already holds keeps it, whatever a plugin or an integration brought
        # under that name since.
        claimed = [
            group
            for group in declared
            if group.name not in self._client_tools.group_names
        ]
        clashes = plugin_clashes(claimed, bound_plugins)
        if clashes:
            raise ClientToolsRejectedError(plugin_clash_message(clashes))
        taken = self._client_tools.integration_clashes(claimed)
        if taken:
            raise ClientToolsRejectedError(
                "; ".join(
                    f"namespace {name!r} is the tool group of an MCP server or "
                    "connector of this Session"
                    for name in taken
                )
            )
        previous = self._client_tools.groups
        self._client_tools.groups = declared
        if runtime is None:
            # An unpromoted Session holds its own groups only; promotion lays the
            # declared groups over them. Core is asked now, with the plugins the
            # Session binds, so a refusal reaches the caller as it would on a
            # promoted Session.
            if core is not None:
                try:
                    await asyncio.to_thread(
                        _check_core_accepts,
                        self._client_tools.over_config(
                            self._with_pending_plugins(core)
                        ),
                    )
                except ValueError as refused:
                    self._client_tools.groups = previous
                    raise ClientToolsRejectedError(str(refused)) from refused
            return
        try:
            await runtime.reconfigure_capability_dimension(
                lambda live: self._client_tools.redeclared(live, previous)
            )
        except HarnessConfigurationRejectedError as refused:
            self._client_tools.groups = previous
            raise ClientToolsRejectedError(str(refused)) from refused
        except BaseException:
            self._client_tools.groups = previous
            raise

    async def _restore_withheld_plugin_groups_locked(self) -> None:
        """Once a declaration committed, offer again the plugin groups it no
        longer hides.

        After the commit, so a failed write leaves the plugins as they were and
        its rollback is checked against them. Best effort: a refusal leaves the
        groups hidden, as they were before the write.
        """
        runtime = self._runtime
        if runtime is None:
            return
        plugins = self._client_tools.restored_plugins(runtime.config.plugins)
        if plugins is None:
            return
        try:
            await runtime.reconfigure_plugins(plugins)
        except Exception:
            logger.warning(
                "Could not offer again the plugin groups a declaration hid",
                extra={"session_id": self._session_id},
                exc_info=True,
            )

    async def _take_inherited_client_tools(self) -> None:
        """As a subagent about to start a Turn, take the tools its root declares now.

        A subagent reads its root's tools rather than being sent them, so one
        that was busy when the root declared others catches up here.
        """
        inherited = self._client_tools.inherited()
        if inherited is None or inherited == self._client_tools.groups:
            return
        async with self._lifecycle_lock:
            # A running Turn keeps the tools it started with.
            if self._running_or_scheduled_turn_id() is not None:
                return
            try:
                await self._declare_client_tools_locked(inherited)
            except ClientToolsRejectedError as refused:
                # The subagent keeps the tools it had; its root's Turn goes on.
                self.publish_notice(
                    "This subagent keeps its earlier tools: it cannot offer the "
                    f"ones its root declares now: {refused}",
                    code=DECLARED_TOOLS_LEFT_OUT,
                )
                return
            await self._restore_withheld_plugin_groups_locked()

    def _with_pending_plugins(self, core: RustHarnessConfig) -> RustHarnessConfig:
        binding = self._pending_plugin_binding
        if binding is None or core.plugins:
            return core
        return core.model_copy(update={"plugins": list(binding.definitions)})

    def configuration_over(self, config: RustHarnessConfig) -> RustHarnessConfig:
        """`config`, carrying whatever this session has been told since.

        An unpromoted session holds its latest complete Core configuration.
        Session identity and bound plugins still come from the caller because
        promotion owns those values.
        """
        pending = self._pending_core_config
        if pending is None:
            return config
        return pending.model_copy(
            update={"task_id": config.task_id, "plugins": config.plugins}, deep=True
        )

    def _fork_configuration_over(self, config: RustHarnessConfig) -> RustHarnessConfig:
        """Merge this live Session into a child-owned Core configuration."""
        current = self._pending_core_config
        if current is None and self._runtime is not None:
            current = self._runtime.config
        if current is None:
            return config
        capabilities = current.capabilities.model_copy(
            update={
                "hook_bindings": config.capabilities.hook_bindings,
                "tool_groups": config.capabilities.tool_groups,
            },
            deep=True,
        )
        return current.model_copy(
            update={
                "task_id": config.task_id,
                "plugins": config.plugins,
                "capabilities": capabilities,
                "settings": with_agent_operations_of(config.settings, current.settings),
            },
            deep=True,
        )

    async def reconfigure_system_instructions(self, instructions: str) -> None:
        """Replace the instructions Core builds its system prompt from; the next
        turn runs on the rebuilt prompt. Only between turns. A Session not
        promoted yet is created with the instructions.
        """
        async with self._lifecycle_lock:
            self._reject_compaction()
            self._reject_active_turn()
            runtime = self._runtime
            if runtime is None:
                pending = self._pending_core_config
                if pending is not None:
                    self._pending_core_config = pending.model_copy(
                        update={"system_instructions": instructions}
                    )
                return
            await runtime.reconfigure_instructions(instructions)

    async def record_live_agent_change(
        self, adapter_config: LocalRuntimeAdapterConfig
    ) -> None:
        """Journal the agent a mid-turn ``apply_adapter_config`` switched to."""
        await self._record_agent_move(adapter_config, self._runtime)

    async def _record_agent_move(
        self,
        adapter_config: LocalRuntimeAdapterConfig,
        runtime: DurableSessionRuntime | None,
    ) -> None:
        agent = adapter_config.active_agent
        if agent is None:
            return
        if (
            runtime is not None
            and self._active_agent is not None
            and agent != self._active_agent
        ):
            await runtime.record_agent_change(agent, turn_id=self.active_turn_id)
        self._active_agent = agent

    def apply_adapter_config(self, adapter_config: LocalRuntimeAdapterConfig) -> None:
        """Apply local runtime config within the Session's current workspace."""
        if self._action_adapter is None:
            self._raise_not_implemented("apply_adapter_config")
        adapter_config = adapter_config.with_workspace(self._workspace)
        if self._runtime is not None:
            self._runtime.configure_process_config(adapter_config)
        self._action_adapter.configure(adapter_config)
        self._adapter_config = adapter_config
        if self._runtime is None:
            self._pending_adapter_config = adapter_config

    def move_workspace(
        self,
        workspace: SessionWorkspace,
        *,
        on_moved: Callable[[SessionWorkspace], Awaitable[None]] | None = None,
        on_dropped: Callable[[], Awaitable[None]] | None = None,
        keep_widened: Callable[[Path], bool] | None = None,
    ) -> None:
        """Move the Session to ``workspace`` at its next model step.

        Unlike ``relocate``, this is allowed mid-turn: a tool can ask for it.
        The calls of the current step keep the directory they were planned in;
        the move lands before the next completion, or when the next turn opens
        if the turn ended first: the agent was told it moved. A relocation or a
        rewind drops it, since it would land over the user's choice or over a
        transcript that no longer asked for it. Tool roots and execution move;
        the configuration the
        Session was derived from does not. ``on_moved`` runs once it has landed,
        before anything runs in the new directory; ``on_dropped`` runs when the
        move does not land, whether it failed, a relocation or a rewind dropped
        it, or the Session closed first, so the host can undo what it set up.
        When ``keep_widened`` is given, only widened roots it accepts stay when
        the move lands.
        """
        if self._adapter_config is None:
            raise RuntimeError("A Session without a configuration cannot move")
        self._staged_workspace = workspace
        self._on_workspace_moved = on_moved
        self._on_workspace_move_dropped = on_dropped
        self._keep_widened = keep_widened

    @property
    @asynccontextmanager
    async def _lifecycle_lock(self) -> AsyncIterator[None]:
        """Commands and workspace changes; a summary holds only the command lock."""
        async with self._command_lock, self._workspace_lock:
            yield

    async def widen_workspace(self, roots: tuple[Path, ...]) -> bool:
        """Add ``roots`` to the directories the Session works in, now and in
        every workspace a pending or later move lands, while it is open.

        For a client attaching to a running Session. Unlike
        ``move_workspace``, this lands mid-turn: the cwd stays and no root
        goes, so no planned call loses its directory. Nothing is stored: a
        reopen works in the folders its client names. Returns whether the
        current workspace changed.
        """
        async with self._workspace_lock:
            if self._adapter_config is None:
                raise RuntimeError("A Session without a configuration cannot widen")
            kept = tuple(dict.fromkeys((*self._widened_roots, *roots)))
            current = self._adapter_config.workspace
            changed = widened_workspace(current, kept) != current
            if kept == self._widened_roots and not changed:
                return False
            await self._apply_local_config_locked(
                self._adapter_config, widened_roots=kept
            )
            self._widened_roots = kept
        if changed:
            await self.reconfigure_subagents(self._adapter_config)
        return changed

    @property
    def widened_roots(self) -> tuple[Path, ...]:
        """The widened folders the workspace works in."""
        return tuple(r for r in self._widened_roots if r in self._workspace.roots)

    def _widened_for_move(
        self, keep_widened: Callable[[Path], bool] | None
    ) -> tuple[Path, ...]:
        if keep_widened is None:
            return self._widened_roots
        return tuple(root for root in self._widened_roots if keep_widened(root))

    @property
    def next_workspace(self) -> SessionWorkspace:
        """Where the Session runs from its next step, a pending move included."""
        if self._staged_workspace is None:
            return self._workspace
        return widened_workspace(
            self._staged_workspace, self._widened_for_move(self._keep_widened)
        )

    async def drop_workspace_move(self) -> None:
        on_dropped = self._take_workspace_move()
        if on_dropped is not None:
            await on_dropped()

    def _take_workspace_move(self) -> Callable[[], Awaitable[None]] | None:
        on_dropped = (
            self._on_workspace_move_dropped
            if self._staged_workspace is not None
            else None
        )
        self._staged_workspace = None
        self._on_workspace_moved = None
        self._on_workspace_move_dropped = None
        self._keep_widened = None
        return on_dropped

    async def _settle_workspace_move(self) -> None:
        """Land a pending move, or fail the step that needed it.

        A move that cannot be persisted, or whose ``on_moved`` raises, is rolled
        back with the configuration it changed, and the error ends the turn: the
        agent was told it would run in the new directory, so running on in the
        old one is worse, and a host that did not follow must not be left
        pointing elsewhere.
        """
        workspace = self._staged_workspace
        if workspace is None:
            return
        keep_widened = self._keep_widened
        on_moved = self._on_workspace_moved
        on_dropped = self._take_workspace_move()
        if (
            widened_workspace(workspace, self._widened_for_move(keep_widened))
            == self._workspace
            and self._widened_for_move(keep_widened) == self._widened_roots
        ):
            return
        try:
            async with self._lifecycle_lock:
                previous_config = self._adapter_config
                assert previous_config is not None
                previous_widened = self._widened_roots
                kept_widened = self._widened_for_move(keep_widened)
                moved_config = previous_config.with_workspace(workspace)
                await self._apply_local_config_locked(
                    moved_config, widened_roots=kept_widened
                )
                self._widened_roots = kept_widened
            try:
                if on_moved is not None:
                    await on_moved(self._workspace)
            except BaseException as exc:
                try:
                    async with self._lifecycle_lock:
                        restored_widened = tuple(
                            dict.fromkeys((*previous_widened, *self._widened_roots))
                        )
                        await self._apply_local_config_locked(
                            previous_config, widened_roots=restored_widened
                        )
                        self._widened_roots = restored_widened
                        restored = self._adapter_config
                        assert restored is not None
                except BaseException as rollback_error:
                    exc.add_note(f"Rolling the move back failed: {rollback_error!r}")
                    raise exc
                await self.reconfigure_subagents(restored)
                raise
        except BaseException:
            if on_dropped is not None:
                await on_dropped()
            raise
        landed = self._adapter_config
        assert landed is not None
        await self.reconfigure_subagents(landed)

    async def _apply_local_config_locked(
        self,
        local_config: LocalRuntimeAdapterConfig,
        *,
        widened_roots: tuple[Path, ...] | None = None,
    ) -> None:
        """Apply and persist local config without exposing a failed workspace move.

        Every config apply, widening and workspace move passes here and
        keeps the widened roots (``widened_roots`` for a widening still
        landing).
        """
        if self._action_adapter is None:
            self._raise_not_implemented("apply_adapter_config")
        previous_config = self._adapter_config
        assert previous_config is not None
        local_config = local_config.with_workspace(
            widened_workspace(
                local_config.workspace,
                self._widened_roots if widened_roots is None else widened_roots,
            )
        )
        self._workspace = local_config.workspace
        try:
            self.apply_adapter_config(local_config)
            await self._persist_workspace_locked()
        except BaseException:
            self._workspace = previous_config.workspace
            self.apply_adapter_config(previous_config)
            raise

    async def adopt_child_binding(
        self,
        adapter_config: LocalRuntimeAdapterConfig,
        binding: ResolvedChildSessionBinding,
    ) -> None:
        """Adopt a child binding and persist its workspace and identity together."""
        async with self._lifecycle_lock:
            if self._action_adapter is None:
                self._raise_not_implemented("apply_adapter_config")
            previous_config = self._adapter_config
            assert previous_config is not None
            self._workspace = adapter_config.workspace
            self.apply_adapter_config(adapter_config)
            metadata_update = {
                "cwd": str(adapter_config.workspace.cwd),
                "subagent_template_digest": binding.template_digest,
                "subagent_policy_ceiling_digest": binding.policy_ceiling_digest,
            }
            try:
                runtime = self._runtime
                if runtime is not None:
                    await runtime.update_runtime_state(
                        lambda state: state.model_copy(
                            update={
                                "session_metadata": state.session_metadata.model_copy(
                                    update=metadata_update
                                )
                            },
                            deep=True,
                        )
                    )
            except BaseException:
                self._workspace = previous_config.workspace
                self.apply_adapter_config(previous_config)
                raise
            if self._session_metadata is not None:
                self._session_metadata.cwd = metadata_update["cwd"]
                self._session_metadata.subagent_template_digest = (
                    binding.template_digest
                )
                self._session_metadata.subagent_policy_ceiling_digest = (
                    binding.policy_ceiling_digest
                )

    async def reconfigure_subagents(
        self, adapter_config: LocalRuntimeAdapterConfig
    ) -> None:
        """Propagate an adapter config change to subagent bindings and children.

        Calls run one at a time and push the configuration the Session runs
        when each one's turn comes (``adapter_config`` only before it has
        one), so a slower earlier call cannot leave subagents on an older one.
        Safe to call mid-turn: this only touches subagent state, not the
        parent's running turn.
        """
        if self._on_reconfigure_subagents is None:
            return
        async with self._subagent_reconfigure_lock:
            try:
                await self._on_reconfigure_subagents(
                    self._adapter_config or adapter_config
                )
            except Exception:
                logger.warning(
                    "Failed to reconfigure subagents after adapter update",
                    exc_info=True,
                )

    async def apply_capabilities(
        self,
        capabilities: RustHarnessCapabilitySet,
        *,
        plugins: tuple[RustPluginContextDefinition, ...] | None = None,
    ) -> None:
        runtime = self._runtime
        if runtime is None:
            pending = self._pending_core_config
            if pending is None:
                raise RuntimeError(
                    "unpromoted session is missing its Core configuration"
                )
            self._pending_core_config = pending.model_copy(
                update={"capabilities": capabilities}, deep=True
            )
            return
        await runtime.reconfigure_skills(capabilities.skills)
        if plugins is not None:
            await runtime.reconfigure_plugins(plugins)

    async def _apply_runtime_config_locked(
        self,
        runtime: DurableSessionRuntime,
        core_config: RustHarnessConfig,
        local_config: LocalRuntimeAdapterConfig,
    ) -> None:
        # As at a restore: what the model is told about idle starts follows the local
        # configuration's ``ExperimentalIdleStarts``.
        settings = with_idle_start_guidance(
            core_config, local_config, root=not self._is_subagent
        ).settings
        await runtime.reconfigure_settings(settings)
        await runtime.reconfigure_skills(core_config.capabilities.skills)
        await self._apply_local_config_locked(local_config)
        # Both guards in ``apply_config`` mean this only runs between turns,
        # which is when the new model actually takes over. A session opened
        # without a configuration has no model to have moved from.
        model = local_config.active_model.model
        if self._active_model is not None and model != self._active_model:
            await runtime.record_model_change(model)
        self._active_model = model
        await self._record_agent_move(local_config, runtime)

    async def apply_config(
        self,
        config: SessionConfig,
        *,
        allow_reserved_turn: bool = False,
        client_tools: Sequence[RustToolGroupDefinition] | None = None,
    ) -> None:
        """Apply one complete Core and local execution configuration.

        Before promotion, the complete Core configuration is retained for
        creation. A resident Core receives only its reconfigurable dimensions.
        In both cases, the attached workspace is the session's canonical source
        for execution, persistence, and model-facing configuration.

        ``client_tools``, when given, replaces the tools a Session API client
        declared, together with the rest: a refusal of either applies neither,
        and Core's refusal of the tools raises ``ClientToolsRejectedError``.
        Subagents take the new tools when they next start a Turn.
        """
        await self._apply_config(
            config,
            allow_reserved_turn=allow_reserved_turn,
            client_tools=None if client_tools is None else tuple(client_tools),
        )

    async def _apply_config(
        self,
        config: SessionConfig,
        *,
        allow_reserved_turn: bool,
        client_tools: tuple[RustToolGroupDefinition, ...] | None = None,
    ) -> None:
        core_config = config.core
        local_config = config.local
        async with self._lifecycle_lock:
            self._reject_compaction()
            if (
                not allow_reserved_turn
                or self._running_or_scheduled_turn_id() is not None
            ):
                self._reject_active_turn()
            previous_client_tools = self._client_tools.groups
            if client_tools is not None:
                # First: Core is likelier to refuse the tools than the route,
                # and a refusal here leaves everything as it was.
                await self._declare_client_tools_locked(
                    client_tools, pending_core=core_config
                )
            # Subagents read the declared tools when they next start a Turn: a
            # write that changes only those leaves their configuration alone.
            reconfigure_subagents = (
                client_tools is None or local_config != self._adapter_config
            )
            try:
                await self._apply_config_locked(
                    core_config,
                    local_config,
                    reconfigure_subagents=reconfigure_subagents,
                )
            except BaseException as exc:
                if client_tools is not None:
                    await self._restore_client_tools_locked(previous_client_tools, exc)
                raise
            if client_tools is not None:
                await self._restore_withheld_plugin_groups_locked()

    async def _restore_client_tools_locked(
        self, previous: tuple[RustToolGroupDefinition, ...], cause: BaseException
    ) -> None:
        """Put back the declared groups a failed configuration change replaced.

        A failure here is noted on ``cause``, which stays the error raised.
        """
        try:
            await self._declare_client_tools_locked(previous)
        except Exception as rollback_error:
            logger.warning(
                "Could not restore the declared client tools",
                extra={"session_id": self._session_id},
                exc_info=True,
            )
            cause.add_note(f"Failed to restore the declared tools: {rollback_error}")

    async def _apply_config_locked(
        self,
        core_config: RustHarnessConfig,
        local_config: LocalRuntimeAdapterConfig,
        *,
        reconfigure_subagents: bool = True,
    ) -> None:
        runtime = self._runtime
        if runtime is None:
            previous_core_config = self._pending_core_config
            self._pending_core_config = core_config
            try:
                await self._apply_local_config_locked(local_config)
            except BaseException:
                self._pending_core_config = previous_core_config
                raise
            # Nothing to record into yet, but this is the model the session
            # now runs: leaving the tracker behind would report the move
            # again once a runtime exists.
            self._active_model = local_config.active_model.model
            self._active_agent = local_config.active_agent
            if reconfigure_subagents:
                await self.reconfigure_subagents(local_config)
            return
        await self._apply_runtime_config_locked(runtime, core_config, local_config)
        if reconfigure_subagents:
            await self.reconfigure_subagents(local_config)

    async def relocate(  # noqa: PLR0913 - a move replaces every configuration part
        self,
        config: SessionConfig,
        checkpoint: JsonObject,
        *,
        history_limit: int,
        plugins: SessionPluginBinding,
        plugin_provider: SessionPluginProvider | None,
        release_plugins: Callable[[], Awaitable[None]] | None,
        read_plugin_info: Callable[[], Awaitable[PluginInfo]] | None,
        unpromoted_core: RustHarnessConfig,
        hook_bindings: Sequence[RustHarnessHookBinding],
        hook_handlers: HookHandlers | None = None,
        foreign_hook_handlers: HookHandlers | None = None,
    ) -> SessionSnapshot:
        """Move an idle Session and persist the cwd with its public checkpoint.

        ``config.core`` is the complete Core configuration a promoted Session
        runs at the destination. A Session not promoted yet holds
        ``unpromoted_core`` instead, with ``hook_bindings`` in its metadata:
        promotion composes the Session's hook bindings and integration tool
        groups on top of that configuration, so it must carry neither. Either
        way, the move replaces the Session's Core configuration with the one
        derived for the destination.
        """
        await self._wait_for_ended_turns()
        async with self._lifecycle_lock:
            self._reject_compaction()
            self._reject_relocation_while_busy()
            await self.drop_workspace_move()
            destination = config.local.workspace
            if destination == self._workspace:
                return self._snapshot(history_limit)

            runtime = self._runtime
            if runtime is None:
                self._relocate_ephemeral_locked(
                    config,
                    checkpoint,
                    plugins,
                    unpromoted_core,
                    hook_bindings,
                    hook_handlers,
                    foreign_hook_handlers,
                )
            else:
                await self._relocate_durable_locked(
                    runtime,
                    config,
                    checkpoint,
                    plugins,
                    hook_bindings,
                    hook_handlers,
                    foreign_hook_handlers,
                )
            self._widened_roots = ()
            await self._adopt_plugin_provider(
                plugin_provider, release_plugins, read_plugin_info
            )
            if runtime is not None:
                # After the adoption: the rebind goes through the Session's
                # provider, which must be the destination's by now.
                await self.reconfigure_subagents(config.local)
            return self._snapshot(history_limit)

    def _relocate_ephemeral_locked(
        self,
        config: SessionConfig,
        checkpoint: JsonObject,
        plugins: SessionPluginBinding,
        unpromoted_core: RustHarnessConfig,
        hook_bindings: Sequence[RustHarnessHookBinding],
        hook_handlers: HookHandlers | None,
        foreign_hook_handlers: HookHandlers | None,
    ) -> None:
        previous_core_config = self._pending_core_config
        previous_plugin_binding = self._pending_plugin_binding
        previous_local_config = self._adapter_config
        previous_workspace = self._workspace
        previous_foreign_hook_handlers = self._foreign_hook_handlers
        previous_hook_configuration = self._hook_configuration()
        self._pending_core_config = unpromoted_core
        self._pending_plugin_binding = plugins
        self._workspace = config.local.workspace
        try:
            self.apply_adapter_config(config.local)
            # No Runtime yet, so this installs only the hook handlers: promotion
            # composes the bindings from ``unpromoted_core`` and ``hook_bindings``.
            self._configure_relocated_hooks(
                config.core.capabilities, hook_handlers, foreign_hook_handlers
            )
        except BaseException as exc:
            self._pending_core_config = previous_core_config
            self._pending_plugin_binding = previous_plugin_binding
            self._workspace = previous_workspace
            self._adapter_config = previous_local_config
            if previous_local_config is not None:
                try:
                    self.apply_adapter_config(previous_local_config)
                except BaseException as rollback_error:
                    exc.add_note(
                        f"Failed to restore local configuration: {rollback_error}"
                    )
            try:
                self._restore_hook_configuration(
                    previous_hook_configuration, previous_foreign_hook_handlers
                )
            except BaseException as rollback_error:
                exc.add_note(f"Failed to restore hooks: {rollback_error}")
            raise
        if self._session_metadata is None:
            raise RuntimeError("ephemeral session is missing its metadata")
        relocated = self._session_metadata.relocated_to(str(config.local.workspace.cwd))
        self._session_metadata.cwd = relocated.cwd
        self._session_metadata.origin_cwd = relocated.origin_cwd
        self._session_metadata.hook_bindings = list(hook_bindings)
        now = _now_milliseconds()
        self._state = self._state.model_copy(
            update={
                "session": self._state.session.model_copy(update={"updated_at": now}),
                "history": self._state.history.model_copy(
                    update={
                        "entries": appended_history(
                            self._state.history.entries, (checkpoint,)
                        )
                    }
                ),
            }
        )
        self._active_model = config.local.active_model.model
        self._publish_session_state_update()

    async def _relocate_durable_locked(
        self,
        runtime: DurableSessionRuntime,
        config: SessionConfig,
        checkpoint: JsonObject,
        plugins: SessionPluginBinding,
        hook_bindings: Sequence[RustHarnessHookBinding],
        hook_handlers: HookHandlers | None,
        foreign_hook_handlers: HookHandlers | None,
    ) -> None:
        previous_core_config = runtime.config
        previous_local_config = self._adapter_config
        if previous_local_config is None:
            raise RuntimeError(
                "resident session is missing its local runtime configuration"
            )
        previous_foreign_hook_handlers = self._foreign_hook_handlers
        previous_hook_configuration = self._hook_configuration()
        try:
            await runtime.reconfigure_configuration(
                self._client_tools.over_config(config.core)
            )
            self._workspace = config.local.workspace
            self.apply_adapter_config(config.local)
            self._configure_relocated_hooks(
                config.core.capabilities, hook_handlers, foreign_hook_handlers
            )
            model = config.local.active_model.model
            metadata = await runtime.relocate_session(
                str(config.local.workspace.cwd),
                checkpoint,
                plugin_lock=plugins.lock,
                hook_bindings=hook_bindings,
                model=model if model != self._active_model else None,
            )
        except BaseException as exc:
            rollback_errors = await self._restore_durable_relocation_configuration(
                runtime,
                previous_core_config,
                previous_local_config,
                previous_hook_configuration,
                previous_foreign_hook_handlers,
            )
            for dimension, rollback_error in rollback_errors:
                exc.add_note(
                    f"Failed to restore {dimension}: "
                    f"{type(rollback_error).__name__}: {rollback_error}"
                )
            raise
        self._client_tools.withhold(config.core)
        self._session_metadata = metadata
        self._active_model = model

    async def _adopt_plugin_provider(
        self,
        provider: SessionPluginProvider | None,
        release_plugins: Callable[[], Awaitable[None]] | None,
        read_plugin_info: Callable[[], Awaitable[PluginInfo]] | None,
    ) -> None:
        """Make ``provider``, which already bound this Session's set, its owner."""
        previous_provider = self._plugin_provider
        self._plugin_provider = provider
        self._release_plugins = release_plugins
        self._read_plugin_info = read_plugin_info
        if previous_provider is provider:
            return
        # The previous release callable is never called here: providers stage
        # each session's runtime files under the same per-session folder, so
        # after the new provider's bind it would delete the ``.runtime``
        # directory that bind just set up. ``adopt_plugin_provider`` releases
        # the previous provider before the new bind; a relocation leaves the
        # previous set to be reaped when the old process context exits.

    def _unpromoted_plugin_lock(self) -> PluginLockV1:
        """The lock of the set a Session not promoted yet will promote with."""
        if self._runtime is not None or self._promote_on_start is None:
            self._raise_not_implemented("promoted plugin provider adoption")
        binding = self._pending_plugin_binding or empty_plugin_binding()
        return binding.lock

    async def _adopt_unpromoted_plugins(
        self,
        plugins: SessionPluginBinding,
        provider: SessionPluginProvider,
        release_plugins: Callable[[], Awaitable[None]],
        read_plugin_info: Callable[[], Awaitable[PluginInfo]],
    ) -> None:
        """Promote with ``plugins``, which ``provider`` bound, and own them there.

        No turn check: a Session not promoted yet runs no Turn, and a reserved
        one promotes with the set in place when it starts.
        """
        if self._runtime is not None or self._promote_on_start is None:
            self._raise_not_implemented("promoted plugin provider adoption")
        self._pending_plugin_binding = plugins
        await self._adopt_plugin_provider(provider, release_plugins, read_plugin_info)

    @property
    def _bound_plugin_provider(self) -> SessionPluginProvider | None:
        """The provider whose materialized set this Session currently owns."""
        return self._plugin_provider

    async def _restore_durable_relocation_configuration(
        self,
        runtime: DurableSessionRuntime,
        core_config: RustHarnessConfig,
        local_config: LocalRuntimeAdapterConfig,
        hook_configuration: HookConfiguration | None,
        foreign_hook_handlers: HookHandlers,
    ) -> list[tuple[str, BaseException]]:
        """Best-effort rollback for a relocation that did not durably commit."""
        errors: list[tuple[str, BaseException]] = []
        try:
            self._workspace = local_config.workspace
            self.apply_adapter_config(local_config)
        except BaseException as exc:
            errors.append(("local configuration", exc))
        try:
            self._restore_hook_configuration(hook_configuration, foreign_hook_handlers)
        except BaseException as exc:
            errors.append(("hooks", exc))
        try:
            await runtime.reconfigure_configuration(core_config)
        except BaseException as exc:
            errors.append(("Core configuration", exc))
        return errors

    def _hook_configuration(self) -> HookConfiguration | None:
        if self._action_adapter is None:
            return None
        return self._action_adapter.hook_configuration

    def _configure_relocated_hooks(
        self,
        capabilities: RustHarnessCapabilitySet,
        hook_handlers: HookHandlers | None,
        foreign_hook_handlers: HookHandlers | None,
    ) -> None:
        if foreign_hook_handlers is not None:
            self._foreign_hook_handlers = foreign_hook_handlers
        if self._action_adapter is None or hook_handlers is None:
            return
        foreign_ids = foreign_binding_ids(self._foreign_hook_handlers)
        self._action_adapter.configure_hooks(
            hook_handlers,
            foreign_ids,
            (
                self._runtime.append_provisional_completion_content
                if self._runtime is not None
                and streams_provisional_content(
                    hook_handlers, capabilities.hook_bindings
                )
                else None
            ),
            (
                self._runtime.append_provisional_tool_output
                if self._runtime is not None
                and streams_tool_output(capabilities.hook_bindings, foreign_ids)
                else None
            ),
        )

    def _restore_hook_configuration(
        self, previous: HookConfiguration | None, foreign_hook_handlers: HookHandlers
    ) -> None:
        self._foreign_hook_handlers = foreign_hook_handlers
        if self._action_adapter is None or previous is None:
            return
        self._action_adapter.configure_hooks(*previous)

    @property
    def _image_source_roots(self) -> tuple[Path, ...]:
        roots = self._workspace.roots
        if self._attachments_root is None or self._attachments_root in roots:
            return roots
        return roots + (self._attachments_root,)

    async def read(self, params: SessionReadParams) -> SessionReadResult:
        return SessionReadResult(snapshot=self._snapshot(params.history_limit))

    async def stop_background_process(
        self, process_id: str
    ) -> BackgroundProcessStopResult:
        runtime = self._runtime_for_host()
        return await runtime.stop_background_process(process_id)

    async def read_background_process_output(
        self, request: BackgroundProcessOutputRead
    ) -> BackgroundProcessOutputResult:
        runtime = self._runtime_for_host()
        return await runtime.read_background_process_output(request)

    async def subscribe(self, params: SessionReadParams) -> HarnessSessionSubscription:
        # Snapshot creation and subscriber registration contain no await, so a
        # Runtime event cannot land between them on the Session event loop.
        snapshot = self._snapshot(params.history_limit)
        events = self._event_subscriptions.subscribe()
        self._publish_held_notices()
        return HarnessSessionSubscription(snapshot=snapshot, events=events)

    async def rename(
        self, title: str, *, source: TitleSource = "manual"
    ) -> SessionSnapshot:
        async with self._lifecycle_lock:
            observed_at = _now_milliseconds()
            if self._runtime is None:
                self._state = renamed_session_state(
                    self._state, title, observed_at=observed_at, source=source
                )
                self._publish_session_state_update()
            else:
                await self._runtime.rename_session(
                    title, observed_at=observed_at, source=source
                )
            return self._snapshot(0)

    def observe_events(
        self,
        observer_id: str,
        observer: Callable[[JsonObject], None],
        *,
        places_notices: bool = True,
    ) -> SessionSnapshot:
        """Atomically attach a non-consuming event observer and return its watermark.

        Notices published before any subscriber stay held: the caller releases them with
        `_publish_held_notices` once its own readers can place them, as a parent does after it
        publishes the child's registration. An observer with ``places_notices`` false, one that
        follows the session without showing it to anyone, keeps them held: they still wait for
        the first subscriber or observer that places them.
        """
        self._event_observers[observer_id] = observer
        if places_notices:
            self._notice_blind_observers.discard(observer_id)
        else:
            self._notice_blind_observers.add(observer_id)
        return self._snapshot(500)

    def stop_observing_events(self, observer_id: str) -> None:
        self._event_observers.pop(observer_id, None)
        self._notice_blind_observers.discard(observer_id)

    def publish_child_event(self, child_session_id: str, event: JsonObject) -> None:
        """Publish a child event on the already-bound parent subscription."""
        self._publish_event({
            "type": "child_session_event",
            "sessionId": child_session_id,
            "event": event,
        })

    def publish_child_registration(
        self, child_session_id: str, snapshot: SessionSnapshot
    ) -> None:
        self._publish_event({
            "type": "child_session_registered",
            "sessionId": child_session_id,
            "snapshot": snapshot.model_dump(mode="json", by_alias=True),
        })

    def guard_request(self) -> None:
        # Requests perform their own operation-specific conflict checks. In
        # particular, shutdown must remain available while deferred events are
        # waiting for a response callback.
        return None

    def _require_session(self, session_id: str) -> None:
        if session_id != self._session_id:
            raise ValueError(f"Session not found: {session_id}")

    async def _wait_for_ended_turns(self) -> None:
        """Let Turns Core has ended finish writing themselves down.

        A Turn publishes its end before its task has answered its command and
        folded the journal, so a Session its clients were just told is idle
        still counts that task as work. Other Turns are not waited on, and a
        settlement still running after the bound is left to the busy check.
        """
        tasks = [
            task
            for task in self._turn_tasks
            if not task.done()
            and (
                task in self._settling_turn_tasks
                or self._task_has_terminal_projection(task)
            )
        ]
        if tasks:
            # asyncio.wait never cancels what it waits on, so neither its
            # timeout nor a caller giving up cuts a Turn's settlement short.
            await asyncio.wait(tasks, timeout=_ENDED_TURN_SETTLE_SECONDS)

    def _reject_relocation_while_busy(self) -> None:
        """Refuse a move while the Session has work or has been shut down.

        A move first waits, outside the lifecycle lock, for ended Turns to
        settle, and ``shutdown`` does not take that lock, so the Session can
        close during the wait. A closed Session has dropped its Runtime: moving
        it now would only rewrite the in-memory config and never write the
        store. Reporting it busy lets the caller retry, and the Host no longer
        has it open then, so the retry moves the stored Session.
        """
        if self._closed or self.has_active_work:
            raise HarnessSessionBusyError(self._session_id)

    def _has_pending_turns(self) -> bool:
        reserved = self._reserved_turn_task
        return any(not task.done() for task in self._turn_tasks) or (
            reserved is not None and not reserved.done()
        )

    def _turn_start_under_way(self) -> bool:
        """A Turn is being started, an idle one included, and has not reached
        Core yet.
        """
        return self._turn_starts_under_way > 0 or any(
            not task.done() for task in self._idle_turn_start_tasks
        )

    @asynccontextmanager
    async def _turn_starting(self) -> AsyncIterator[None]:
        """Hold the turn-start lock for a Turn start, counted from the wait on."""
        self._turn_starts_under_way += 1
        try:
            async with self._turn_start_lock:
                yield
        finally:
            self._turn_starts_under_way -= 1

    async def _wait_for_pending_turns(self) -> None:
        reserved = self._reserved_turn_task
        tasks = tuple(task for task in self._turn_tasks if not task.done()) + (
            (reserved,) if reserved is not None and not reserved.done() else ()
        )
        if tasks:
            await asyncio.gather(*tasks)

    @asynccontextmanager
    async def turn_start_boundary(self) -> AsyncIterator[None]:
        """Wait out any promotion of this Session, and hold off the next.

        A caller changing what a turn's Runtime is built from does it here, so
        no promotion reads it meanwhile. Every promotion holds the lifecycle
        lock; a turn start also holds the turn-start lock, taken first.
        """
        async with self._turn_start_lock, self._lifecycle_lock:
            yield

    @asynccontextmanager
    async def turn_admission_boundary(self) -> AsyncIterator[None]:
        """Wait out a turn already being admitted, without taking the lifecycle lock.

        Used by callers that only need to pass the local runtime's turn-start
        lock (for example, to serialize with queued-prompt draining or a
        deferred first Turn's promotion) without waiting behind long lifecycle
        work such as a compaction's model call.
        """
        async with self._turn_start_lock:
            yield

    async def _run_off_loop[T](
        self, function: Callable[..., T], *args: object, name: str
    ) -> T:
        """Run ``function`` on a worker thread, to its end even when the caller
        is cancelled.

        Shutdown waits for it first, so nothing it writes outlives the Session:
        a delete does not remove the Session's folder under it. A shutdown
        cancelled meanwhile still waits for it and tears the Session down, then
        raises the cancellation.
        """
        if self._closed:
            raise HarnessSessionBusyError(self._session_id)
        work = asyncio.create_task(asyncio.to_thread(function, *args), name=name)
        self._off_loop_work.add(work)
        work.add_done_callback(self._off_loop_work.discard)
        return await finish_despite_cancellation(_awaited(work), name=name)

    async def _wait_for_off_loop_work(self) -> None:
        work = tuple(self._off_loop_work)
        if work:
            await finish_despite_cancellation(
                asyncio.wait(work), name=f"off-loop-work-{self._session_id}"
            )

    async def wait_for_reserved_turn(self) -> None:
        """Wait until any reserved deferred first Turn finishes promoting or ends."""
        await self._reserved_turn_settled.wait()

    @asynccontextmanager
    async def _locked_turn_start(self) -> AsyncIterator[None]:
        """Settle the Turn configuration, then lock other lifecycle changes while a Turn starts."""
        async with self._turn_starting():
            await self._settle_turn_configuration()
            # A subagent's own Turn, an idle start or one a client starts on it,
            # takes its root's current tools too, as a Turn its parent starts does.
            await self._take_inherited_client_tools()
            async with self._lifecycle_lock:
                yield

    def open_callbacks(self) -> tuple[JsonObject, ...]:
        return tuple(self._open_callbacks.values())

    async def recover(
        self, *, once_idle: Callable[[], Awaitable[None]] | None = None
    ) -> None:
        """Settle the restore, then drive any interrupted turn as a live turn."""
        runtime = self._runtime
        if runtime is None:
            return
        recovered = await runtime.prepare_recovery()
        self._advance_watermark(runtime)
        if recovered is not None and recovered.turn_id is not None:
            await self._continue_recovered_turn(
                runtime, recovered, recovered.turn_id, once_idle
            )
            return
        if recovered is not None:
            await runtime.continue_recovery(recovered)
            self._advance_watermark(runtime)
        if once_idle is not None:
            await once_idle()

    async def wait_for_recovered_turn(self) -> None:
        """Wait until the turn ``recover`` continued has ended, however it ends."""
        task = self._recovered_turn_task
        if task is not None:
            await asyncio.wait({task})

    async def _continue_recovered_turn(
        self,
        runtime: DurableSessionRuntime,
        recovered: RecoveredTurn,
        turn_id: str,
        once_idle: Callable[[], Awaitable[None]] | None,
    ) -> None:
        """Replay the interrupted step, then leave the rest of the turn running.

        A failure before that step has work a client can join fails the restore.
        """
        self._after_recovery = once_idle
        self._carried_on_turn_id = turn_id
        live_work = asyncio.Event()

        async def run() -> None:
            await runtime.continue_recovery(recovered, on_live_work=live_work.set)
            self._advance_watermark(runtime)
            await self._settle_recovery(adopt=False)

        self._track_turn_task(
            turn_id,
            run(),
            self._turn_terminal_events.setdefault(turn_id, asyncio.Event()),
        )
        task = self._active_turn_task
        assert task is not None
        self._recovered_turn_task = task
        live = asyncio.ensure_future(live_work.wait())
        try:
            await asyncio.wait({live, task}, return_when=asyncio.FIRST_COMPLETED)
            # ``wait`` reports completion, not success. A replay that fails
            # before the turn has work a client can join is a failed restore.
            if task.done() and not live_work.is_set():
                task.result()
        finally:
            live.cancel()

    def _advance_watermark(self, runtime: DurableSessionRuntime) -> None:
        self._watermark = max(self._watermark, runtime.watermark)
        self._event_id = max(self._event_id, self._watermark)

    async def _settle_recovery(self, *, adopt: bool = True) -> None:
        """Run the deferred settlement once Core is idle; later callers await it.

        A settlement that fails is armed again, so the next idle point retries it.
        A caller that only waited on that failed attempt retries before returning,
        so a turn that joined the failure does not open on the stale catalog.
        """
        while True:
            settlement = self._recovery_settlement
            if settlement is not None:
                await asyncio.shield(settlement)
                # Still the recorded attempt and nothing was re-armed: it finished
                # cleanly. A failure clears the record, and another caller may
                # already have started the retry; this idle point still owes one.
                if (
                    self._after_recovery is None
                    and self._recovery_settlement is settlement
                ):
                    return
                continue
            after_recovery = self._after_recovery
            runtime = self._runtime
            if (
                after_recovery is None
                or runtime is None
                or runtime.inspection.active_turn_id is not None
            ):
                return
            self._after_recovery = None
            settlement = asyncio.ensure_future(
                self._run_recovery_settlement(runtime, after_recovery, adopt=adopt)
            )
            self._recovery_settlement = settlement
            await asyncio.shield(settlement)
            return

    async def _cancel_recovery_settlement(self) -> None:
        self._after_recovery = None
        settlement = self._recovery_settlement
        if settlement is None or settlement.done():
            return
        settlement.cancel()
        with suppress(asyncio.CancelledError):
            await settlement

    async def _run_recovery_settlement(
        self,
        runtime: DurableSessionRuntime,
        after_recovery: Callable[[], Awaitable[None]],
        *,
        adopt: bool,
    ) -> None:
        try:
            if adopt:
                await runtime.adopt_restored_configuration()
            await after_recovery()
        except Exception:
            logger.warning(
                "Unified session could not settle after recovering a turn",
                extra={"harness_backend": "unified", "session_id": self._session_id},
                exc_info=True,
            )
            self._after_recovery = after_recovery
            self._recovery_settlement = None

    async def read_plugin_info(self) -> PluginInfo:
        """Ask the plugin port what this session has bound.

        Routed through the session rather than read off the provider directly
        so that the catalogue a client is told about is the one this session
        bound, not the Host-wide resolve the request was authored from. A
        Runtime with no provider configured has no plugins, and an empty
        catalogue is the honest answer rather than an error.
        """
        if self._read_plugin_info is None:
            return PluginInfo()
        return await self._read_plugin_info()

    async def read_mcp(self) -> MCPRouteSnapshot:
        runtime = self._require_mcp_runtime()
        return runtime.snapshot

    # The four MCP App calls below are ADR 0020 gaps (HAR-1419): the Session
    # API has no procedure for an app's requests to its server yet.
    async def mcp_server_tools(self, server_name: str) -> tuple[MCPToolDescriptor, ...]:
        """Every listed tool of an MCP server, including those the model cannot see."""
        return await self._require_mcp_runtime().server_tools(server_name)

    async def read_mcp_resource(
        self, *, server_name: str, uri: str, admit: MCPReadAdmit
    ) -> JsonObject:
        """Read an MCP server's resource, once ``admit`` lets it."""
        return await self._require_mcp_runtime().read_resource(
            server_name=server_name, uri=uri, admit=admit
        )

    async def call_mcp_server_tool(
        self,
        *,
        server_name: str,
        remote_name: str,
        arguments: JsonObject,
        admit: MCPCallAdmit,
    ) -> MCPNormalizedResult:
        """Call an MCP server's tool by its remote name, outside any turn.

        No hook runs here:
        the caller passes the arguments ``gate_mcp_app_tool_call`` returned, once
        it has checked them and asked for any approval on them, as a model
        call's hooks run before its approval. ``admit`` judges the call again
        when contact starts, on the server it reaches (``MCPCallAdmit``).
        """
        return await self._require_mcp_runtime().call_server_tool(
            server_name=server_name,
            remote_name=remote_name,
            arguments=arguments,
            admit=admit,
        )

    async def gate_mcp_app_tool_call(
        self, *, server_name: str, remote_name: str, arguments: JsonObject
    ) -> JsonObject:
        """The arguments an app's call to a tool runs with, once the hooks let it.

        The session's ``pre_tool_call`` hooks judge it as they judge a model's
        call to the same tool, under the same route name: a deny refuses it
        (``MCPAppToolDenied``); otherwise the arguments they returned, which
        the caller checks against the tool's schema before it asks for any
        approval and calls ``call_mcp_server_tool`` with them. A tool the
        server does not list keeps its arguments: the call fails on its own.
        """
        runtime = self._require_mcp_runtime()
        tool = next(
            (
                tool
                for tool in await runtime.server_tools(server_name)
                if tool.remote_name == remote_name
            ),
            None,
        )
        if tool is None or self._action_adapter is None:
            return arguments
        route = RustProvidedToolCall(
            group_name=tool.group_name,
            tool_name=tool.programmatic_name,
            arguments=arguments,
        )
        bindings = sorted(
            (
                binding
                for binding in self._hook_bindings()
                if binding.point == "pre_tool_call" and _binding_selects(binding, route)
            ),
            key=lambda binding: binding.order,
        )
        if not bindings:
            return arguments
        call_id = f"mcp-app-{secrets.token_hex(8)}"
        output = await self._action_adapter.gate_app_tool_call(
            [binding.id for binding in bindings],
            RustHookToolCall(action_id=call_id, call_id=call_id, call=route),
        )
        if isinstance(output, RustHookSkip):
            raise MCPAppToolDenied(
                "".join(
                    block.text
                    for block in output.reason
                    if isinstance(block, RustTextContentBlock)
                )
            )
        return output.effective_arguments

    async def reconfigure_mcp(
        self,
        configuration: ResolvedMCPCatalog,
        *,
        force_remote_discovery: bool,
        push_to_core: bool = True,
        cached_only: bool = False,
    ) -> MCPRouteSnapshot:
        self._reject_integration_change()
        return await self._require_mcp_runtime().reconfigure(
            configuration,
            force_remote_discovery=force_remote_discovery,
            push_to_core=push_to_core,
            cached_only=cached_only,
        )

    async def discover_pending_mcp(self, *, refresh: bool = True) -> MCPRouteSnapshot:
        """Discover the MCP servers the session opened without.

        Routes only: Core is left alone, so this may run during a turn. Each
        server found reaches Core at the next turn boundary, before the slowest
        is done; ``push_mcp_capabilities`` publishes the result at once. With
        ``refresh`` false, servers routed from old descriptors are not
        rediscovered yet.
        """
        return await self._require_mcp_runtime().discover_pending(
            push_to_core=False, refresh=refresh
        )

    @property
    def mcp_discovery_due(self) -> bool:
        """Whether ``discover_pending_mcp`` has a server to discover or refresh."""
        runtime = self._mcp_runtime
        return runtime is not None and runtime.discovery_due

    @property
    def mcp_servers_failing(self) -> frozenset[str]:
        """The MCP servers whose last discovery in the process failed."""
        runtime = self._mcp_runtime
        return frozenset() if runtime is None else runtime.failing_servers

    async def push_mcp_capabilities(self) -> None:
        await self._require_mcp_runtime().push_snapshot_to_core()

    async def authorization_changed(
        self, *, name: str, descriptor_revision: str
    ) -> MCPRouteSnapshot:
        self._reject_active_turn()
        return await self._require_mcp_runtime().authorization_changed(
            name=name, descriptor_revision=descriptor_revision
        )

    async def suspend_mcp(
        self, *, name: str, tool_name: str | None
    ) -> MCPRouteSnapshot:
        self._reject_integration_change()
        return await self._require_mcp_runtime().suspend(name=name, tool_name=tool_name)

    async def read_connectors(self) -> ConnectorRouteSnapshot:
        return self._require_connector_runtime().snapshot

    async def reconfigure_connectors(
        self,
        catalog: ResolvedConnectorCatalog,
        selection: ResolvedConnectorSelection,
        *,
        push_to_core: bool = True,
    ) -> ConnectorRouteSnapshot:
        # Routes alone, kept from Core, are like discover_pending_mcp: any
        # turn can take them, and they reach Core with the next push.
        if push_to_core:
            self._reject_integration_change()
        elif self._promotion_conflict_id is not None:
            raise HarnessTurnConflictError(self._promotion_conflict_id)
        return await self._require_connector_runtime().reconfigure(
            catalog, selection, push_to_core=push_to_core
        )

    async def push_connector_capabilities(self) -> None:
        await self._require_connector_runtime().push_snapshot_to_core()

    def hold_connector_calls(
        self, *, timeout_s: float
    ) -> AbstractAsyncContextManager[None]:
        """Hold connector calls while the caller loads a new catalog.

        See ``ConnectorRuntime.hold_calls``. Any turn state is fine: the hold
        touches no route and nothing in Core.
        """
        return self._require_connector_runtime().hold_calls(timeout_s=timeout_s)

    async def suspend_connectors(
        self, *, alias: str, tool_name: str | None
    ) -> ConnectorRouteSnapshot:
        self._reject_active_turn()
        return await self._require_connector_runtime().suspend(
            alias=alias, tool_name=tool_name
        )

    async def switch_agent(self, params: object) -> Never:
        self._raise_not_implemented("switch_agent")

    async def update_settings(self, params: object) -> Never:
        self._raise_not_implemented("update_settings")

    async def write_config(self, params: object) -> Never:
        self._raise_not_implemented("write_config")

    async def reload_config(self, params: object) -> Never:
        self._raise_not_implemented("reload_config")

    async def start_turn(
        self, params: object, *, content_meta: JsonObject | None = None
    ) -> object:
        """Start a turn; ``content_meta`` lands on its first content block."""
        async with self._locked_turn_start():
            return await self._start_turn(params, content_meta=content_meta)

    async def start_deferred_turn(
        self, params: DeferredTurnStartParams
    ) -> DeferredTurnStartResult:
        """Accept a turn before slow workspace preparation finishes.

        The response reserves the turn exactly like ``start_turn``. Its
        after-response hook publishes the user message and preparation steps,
        then prepares and promotes the Runtime in the background. This keeps a
        newly created session visible while guaranteeing that no model or tool
        work starts against the pre-preparation cwd.
        """
        async with self._turn_starting(), self._lifecycle_lock:
            self._require_session(params.session_id)
            if params.turn.session_id != params.session_id:
                raise ValueError("Deferred Turn session IDs must match")
            self._reject_compaction()
            self._reject_active_turn()
            if self._turn_queue:
                raise HarnessTurnQueuePendingError()
            if self._runtime is not None:
                raise RuntimeError(
                    "Deferred turn preparation requires an ephemeral session"
                )
            payload = _deferred_turn_start_payload(
                params.turn, image_source_roots=self._image_source_roots
            )
            started_at = _now_milliseconds()

            async def replace_pending_history_entries(
                entries: tuple[PublicHistoryEntry, ...],
            ) -> None:
                async with self._lifecycle_lock:
                    if self._reserved_turn_id != payload.turn_id:
                        return
                    self._replace_turn_history_entries(entries, turn_id=payload.turn_id)

            preparation_context = DeferredTurnPreparationContext(
                session_id=self._session_id,
                turn_id=payload.turn_id,
                started_at=started_at,
                replace_pending_history_entries=replace_pending_history_entries,
            )
            self._reserved_turn_id = payload.turn_id
            self._reserved_turn_started_at = started_at
            self._reserved_turn_settled.clear()

            def after_response() -> None:
                if self._reserved_turn_id != payload.turn_id:
                    return
                accepted_entries = self._publish_reserved_turn_started(
                    payload,
                    started_at=started_at,
                    pending_history_entries=params.prepare.pending_history_entries,
                )
                task = asyncio.create_task(
                    self._finish_deferred_turn(
                        payload,
                        preparation=params.prepare,
                        preparation_context=preparation_context,
                        accepted_history_entries=accepted_entries,
                    )
                )
                self._reserved_turn_task = task
                task.add_done_callback(self._clear_reserved_turn_task)

            def on_response_abandoned() -> None:
                if self._reserved_turn_id != payload.turn_id:
                    return
                self._reserved_turn_id = None
                self._reserved_turn_started_at = None
                self._reserved_turn_settled.set()
                self._schedule_turn_queue_drain()

            return DeferredTurnStartResult(
                turn_id=payload.turn_id,
                session_id=self._session_id,
                started_at=started_at,
                last_event_id=self._current_event_id(),
                after_response=after_response,
                on_response_abandoned=on_response_abandoned,
            )

    async def start_scheduled_turn(
        self, params: object, loop_id: str, *, content_meta: JsonObject | None = None
    ) -> object:
        """Start a loop's turn; ``content_meta`` lands on its first block."""
        async with self._locked_turn_start():
            return await self._start_turn(
                params, scheduled_loop_id=loop_id, content_meta=content_meta
            )

    async def _start_turn(
        self,
        params: object,
        *,
        scheduled_loop_id: str | None = None,
        content_meta: JsonObject | None = None,
    ) -> object:
        self._reject_compaction()
        self._reject_active_turn()
        if self._turn_queue and not self._turn_queue.paused:
            raise HarnessTurnQueuePendingError()
        payload = _turn_start_payload(
            params, image_source_roots=self._image_source_roots
        )
        if content_meta:
            payload = replace(
                payload, content=_with_content_meta(payload.content, content_meta)
            )
        # A paused queue waits for the user, who may still re-run the turn that
        # paused it: a host-injected turn starts ahead of it, and the queue
        # resumes once that turn completes.
        resumes_queue = self._turn_queue.paused and content_is_injected(payload.content)
        if self._turn_queue and not resumes_queue:
            raise HarnessTurnQueuePendingError()
        # Context sent alone is the Turn's own input (see ``_context_input``).
        context = (
            None
            if payload.as_context
            else _sent_context(
                params,
                command_id=payload.client_command_id,
                abandon_on_restart=payload.abandon_on_restart,
                image_source_roots=self._image_source_roots,
            )
        )
        runtime = await self._runtime_for_turn_locked(
            promotion_conflict_id=payload.turn_id
        )
        # Settled before the turn is reserved: the stranded turn's failure is a
        # terminal event, and published from inside the new turn's task it would
        # read as that turn ending and drop its task.
        await runtime.settle_stranded_turn()
        started_at = _now_milliseconds()
        self._reserved_turn_id = payload.turn_id
        self._reserved_turn_started_at = started_at
        if resumes_queue:
            self._queue_resuming_turn_ids.add(payload.turn_id)
        accepted_entries: tuple[JsonObject, ...] = ()
        if scheduled_loop_id is not None:
            accepted_entries = (
                _scheduled_loop_notice(
                    self._session_id, payload.turn_id, scheduled_loop_id
                ),
            )
        elif payload.as_context and _has_user_display_content(payload.content):
            accepted_entries = (
                public_context_input_entry(
                    self._session_id,
                    payload.turn_id,
                    f"context-{payload.turn_id}",
                    payload.content,
                    started_at,
                ),
            )

        def after_response() -> None:
            if self._reserved_turn_id != payload.turn_id:
                return
            self._reserved_turn_started_at = None
            self._schedule_turn(
                runtime,
                payload,
                context=context,
                accepted_public_history_entries=accepted_entries,
            )

        def on_response_abandoned() -> None:
            if self._reserved_turn_id != payload.turn_id:
                return
            self._reserved_turn_id = None
            self._reserved_turn_started_at = None
            self._queue_resuming_turn_ids.discard(payload.turn_id)
            self._queue_released_turn_ids.discard(payload.turn_id)
            self._schedule_turn_queue_drain()

        return _SessionBackendResult(
            response=_TurnStartResponse(
                turn=_PublicTurn(
                    id=payload.turn_id,
                    session_id=self._session_id,
                    status="in_progress",
                    started_at=started_at,
                ),
                last_event_id=self._current_event_id(),
            ),
            after_response=after_response,
            on_response_abandoned=on_response_abandoned,
        )

    def _publish_reserved_turn_started(
        self,
        payload: _TurnStartPayload,
        *,
        started_at: int,
        pending_history_entries: tuple[PublicHistoryEntry, ...],
    ) -> tuple[JsonObject, ...]:
        pending = self._bind_turn_history_entries(
            pending_history_entries, turn_id=payload.turn_id, observed_at=started_at
        )
        # A host-injected Turn stays model-visible but never public. Its user
        # entry is dropped here rather than only in the projection, because
        # accepted entries are replayed into the projection after promotion and
        # would carry the injected prompt back into public history.
        if content_is_injected(payload.content):
            accepted_entries = pending
        else:
            user_entry = public_message_entry(
                self._session_id,
                payload.turn_id,
                f"user-{payload.turn_id}-{payload.client_command_id}",
                "user",
                payload.content,
                started_at,
                "turn_start",
            )
            accepted_entries = (user_entry, *pending)
        history = self._state.history.model_copy(
            update={
                "entries": appended_history(
                    self._state.history.entries, accepted_entries
                )
            }
        )
        preview = self._state.session.preview or first_user_message_preview(
            history.entries
        )
        self._state = self._state.model_copy(
            update={
                "session": self._state.session.model_copy(
                    update={
                        "status": RunningSessionStatus(active_turn_id=payload.turn_id),
                        "updated_at": started_at,
                        "preview": preview,
                    }
                ),
                "history": history,
                "latest_turn": InProgressPublicTurn(
                    id=payload.turn_id,
                    session_id=self._session_id,
                    started_at=started_at,
                ),
            }
        )
        self._publish_session_state_update()
        return accepted_entries

    def _release_reserved_turn(self, turn_id: str | None = None) -> None:
        if turn_id is not None and self._reserved_turn_id != turn_id:
            return
        self._reserved_turn_id = None
        self._reserved_turn_started_at = None
        self._reserved_turn_settled.set()

    async def _finish_deferred_turn(  # noqa: PLR0911 - one return per deferred-turn outcome
        self,
        reserved_payload: _TurnStartPayload,
        *,
        preparation: DeferredTurnPreparation,
        preparation_context: DeferredTurnPreparationContext,
        accepted_history_entries: tuple[JsonObject, ...],
    ) -> None:
        try:
            result = await preparation.run(preparation_context)
        except asyncio.CancelledError:
            self._release_reserved_turn(reserved_payload.turn_id)
            return
        except DeferredTurnPreparationError as exc:
            async with self._lifecycle_lock:
                if self._reserved_turn_id != reserved_payload.turn_id:
                    return
                self._replace_turn_history_entries(
                    exc.history_entries, turn_id=reserved_payload.turn_id
                )
                self._release_reserved_turn(reserved_payload.turn_id)
                self._publish_failed_turn(reserved_payload.turn_id, exc.error)
            return
        except Exception as exc:
            async with self._lifecycle_lock:
                if self._reserved_turn_id != reserved_payload.turn_id:
                    return
                self._release_reserved_turn(reserved_payload.turn_id)
                self._publish_failed_turn(reserved_payload.turn_id, exc)
            return

        async with self._turn_starting(), self._lifecycle_lock:
            if self._reserved_turn_id != reserved_payload.turn_id:
                return
            try:
                payload = _deferred_turn_start_payload(
                    result.runtime_input.turn,
                    image_source_roots=self._image_source_roots,
                )
                payload = _TurnStartPayload(
                    turn_id=reserved_payload.turn_id,
                    content=payload.content,
                    client_command_id=reserved_payload.client_command_id,
                    params=payload.params,
                    abandon_on_restart=reserved_payload.abandon_on_restart,
                )
                if result.history_entries:
                    replacements = self._replace_turn_history_entries(
                        result.history_entries, turn_id=payload.turn_id
                    )
                    replacement_by_id = {
                        cast(str, entry.get("id")): entry for entry in replacements
                    }
                    if replacement_by_id:
                        accepted_history_entries = tuple(
                            replacement_by_id.get(cast(str, entry.get("id")), entry)
                            for entry in accepted_history_entries
                        )
                runtime = await self._runtime_for_turn_locked(
                    promotion_conflict_id=payload.turn_id
                )
                if result.after_promotion is not None:
                    await result.after_promotion()
            except asyncio.CancelledError:
                self._release_reserved_turn(reserved_payload.turn_id)
                raise
            except Exception as exc:
                self._release_reserved_turn(reserved_payload.turn_id)
                self._publish_failed_turn(reserved_payload.turn_id, exc)
                return
            self._release_reserved_turn(reserved_payload.turn_id)
            self._schedule_turn(
                runtime,
                payload,
                accepted_public_history_entries=accepted_history_entries,
            )

    def _bind_turn_history_entries(
        self, entries: tuple[PublicHistoryEntry, ...], *, turn_id: str, observed_at: int
    ) -> tuple[JsonObject, ...]:
        return tuple(
            cast(
                JsonObject,
                entry.model_copy(
                    update={
                        "session_id": self._session_id,
                        "turn_id": turn_id,
                        "created_at": observed_at,
                        "updated_at": observed_at,
                    }
                ).model_dump(mode="json", by_alias=True),
            )
            for entry in entries
        )

    def _replace_turn_history_entries(
        self, entries: tuple[PublicHistoryEntry, ...], *, turn_id: str
    ) -> tuple[JsonObject, ...]:
        if not entries:
            return ()
        now = _now_milliseconds()
        replacements = self._bind_turn_history_entries(
            entries, turn_id=turn_id, observed_at=now
        )
        by_id = {
            cast(str, entry.get("id")): entry
            for entry in replacements
            if isinstance(entry.get("id"), str)
        }
        history_entries = map_entries(
            self._state.history.entries,
            lambda entry: (
                {**by_id[entry_id], "createdAt": entry.get("createdAt", now)}
                if isinstance(entry_id := entry.get("id"), str) and entry_id in by_id
                else entry
            ),
            Scope(entry_ids=frozenset(by_id)),
        )
        self._state = self._state.model_copy(
            update={
                "session": self._state.session.model_copy(update={"updated_at": now}),
                "history": self._state.history.model_copy(
                    update={"entries": history_entries}
                ),
            }
        )
        self._publish_session_state_update()
        return replacements

    def _clear_reserved_turn_task(self, task: asyncio.Task[None]) -> None:
        if task is self._reserved_turn_task:
            self._reserved_turn_task = None
            if not self._reserved_turn_settled.is_set():
                # The task ended before reaching a normal release (for example,
                # cancelled before or while acquiring a lock). Clear the
                # deferred reservation, without touching a scheduled turn's
                # reservation on the success path where ``_reserved_turn_settled``
                # was already set before ``_schedule_turn``.
                self._reserved_turn_id = None
                self._reserved_turn_started_at = None
                self._reserved_turn_settled.set()
        if not task.cancelled() and (exception := task.exception()) is not None:
            logger.exception("Deferred turn task failed", exc_info=exception)

    async def enqueue_turn(self, params: TurnEnqueueParams) -> object:
        self._require_session(params.session_id)
        prepared_entries = _prepare_turn_entries(
            params.entries, image_source_roots=self._image_source_roots
        )
        async with self._lifecycle_lock:
            self._reject_compaction()
            self._reject_held_turn()
            if self._reserved_turn_id is None:
                await self._runtime_for_turn_locked()
            result = self._turn_queue.enqueue(
                params, prepared_entries, created_at=_now_milliseconds()
            )

        def after_response() -> None:
            self._publish_turn_queue_updated()
            self._schedule_turn_queue_drain()

        return _SessionBackendResult(
            response=TurnEnqueueResponse(queue_item_id=result.record.queued_turn.id),
            after_response=None if result.duplicate else after_response,
        )

    async def replace_queued_turn(self, params: TurnQueueReplaceParams) -> object:
        self._require_session(params.session_id)
        prepared_entries = _prepare_turn_entries(
            params.entries, image_source_roots=self._image_source_roots
        )
        enqueue_params = TurnEnqueueParams(
            idempotency_key=params.idempotency_key,
            session_id=params.session_id,
            entries=params.entries,
        )
        async with self._lifecycle_lock:
            self._reject_compaction()
            if self._reserved_turn_id is None:
                await self._runtime_for_turn_locked()
            result = self._turn_queue.replace(
                params.queue_item_id, enqueue_params, prepared_entries
            )

        def after_response() -> None:
            self._publish_turn_queue_updated()
            self._schedule_turn_queue_drain()

        return _SessionBackendResult(
            response=TurnQueueReplaceResponse(
                queue_item_id=result.record.queued_turn.id
            ),
            after_response=None if result.duplicate else after_response,
        )

    async def start_queued_turn_edit(self, params: TurnQueueEditStartParams) -> object:
        self._require_session(params.session_id)
        async with self._lifecycle_lock:
            self._reject_compaction()
            edit = self._turn_queue.start_edit(
                params.queue_item_id, str(params.edit_id)
            )
            self._publish_turn_queue_updated()
            return _SessionBackendResult(
                response=TurnQueueEditStartResponse(queue_item_id=edit.queue_item_id)
            )

    async def save_queued_turn_edit(self, params: TurnQueueEditSaveParams) -> object:
        self._require_session(params.session_id)
        stored_params = params.model_copy(deep=True)
        edit_id = str(stored_params.edit_id)
        async with self._lifecycle_lock:
            key = stored_params.idempotency_key
            receipt = self._turn_queue_edit_save_receipts.get(key)
            if receipt is not None:
                if receipt.edit_id != edit_id or receipt.params != stored_params:
                    raise HarnessTurnQueueIdempotencyConflictError(key)
                return _SessionBackendResult(
                    response=TurnQueueEditSaveResponse(
                        queue_item_id=receipt.queue_item_id
                    )
                )

            self._reject_compaction()
            prepared_entries = _prepare_turn_entries(
                stored_params.entries, image_source_roots=self._image_source_roots
            )
            enqueue_params = TurnEnqueueParams(
                idempotency_key=key,
                session_id=stored_params.session_id,
                entries=stored_params.entries,
            )
            result = self._turn_queue.save_edit(
                stored_params.queue_item_id, edit_id, enqueue_params, prepared_entries
            )
            self._turn_queue_edit_save_receipts[key] = _QueuedTurnEditSaveReceipt(
                edit_id=edit_id,
                params=stored_params,
                queue_item_id=result.record.queued_turn.id,
            )
            self._publish_turn_queue_updated()
            self._schedule_turn_queue_drain()
            return _SessionBackendResult(
                response=TurnQueueEditSaveResponse(
                    queue_item_id=result.record.queued_turn.id
                )
            )

    async def cancel_queued_turn_edit(
        self, params: TurnQueueEditCancelParams
    ) -> object:
        self._require_session(params.session_id)
        async with self._lifecycle_lock:
            canceled = self._turn_queue.cancel_edit(
                params.queue_item_id, str(params.edit_id)
            )
            if canceled:
                self._publish_turn_queue_updated()
                self._schedule_turn_queue_drain()
            return _SessionBackendResult(response=TurnQueueEditCancelResponse())

    async def abandon_queued_turn_edit(
        self, params: TurnQueueEditAbandonParams
    ) -> object:
        self._require_session(params.session_id)
        async with self._lifecycle_lock:
            if self._turn_queue.abandon_edit(params.queue_item_id, str(params.edit_id)):
                self._publish_turn_queue_updated()
            return _SessionBackendResult(response=TurnQueueEditAbandonResponse())

    def abandon_compaction_reply(self) -> None:
        """The writer is gone: publish what it held without cancelling the summary."""
        if (hold := self._compaction) is None or hold.detached:
            return
        hold.detached = True
        if hold.settled:
            self._release_compaction(hold)
        else:
            self._drain_compaction_events(hold)

    async def abandon_active_queued_turn_edit(self) -> None:
        # Disconnect cannot wait for the summarizer. No new edit can be admitted
        # during compaction, and dropping the existing one does not start a Turn.
        if self._compaction is not None:
            self._abandon_active_edit()
            return
        # A compaction queued for the command lock ahead of this keeps it for
        # its whole summary once it takes it: wait for the lock only until then.
        started = asyncio.ensure_future(self._compaction_started.wait())
        locked = asyncio.ensure_future(self._abandon_active_edit_locked())
        try:
            await asyncio.wait((started, locked), return_when=asyncio.FIRST_COMPLETED)
            if not locked.done() and self._compaction is not None:
                self._abandon_active_edit()
                return
            await locked
        finally:
            started.cancel()
            locked.cancel()
            await asyncio.gather(started, locked, return_exceptions=True)

    async def _abandon_active_edit_locked(self) -> None:
        async with self._lifecycle_lock:
            self._abandon_active_edit()

    def _abandon_active_edit(self) -> None:
        if self._turn_queue.abandon_active_edit():
            self._publish_turn_queue_updated()

    async def read_turn_queue(self, params: TurnQueueReadParams) -> object:
        self._require_session(params.session_id)
        async with self._lifecycle_lock:
            return _SessionBackendResult(
                response=TurnQueueReadResponse(queue=self.turn_queue)
            )

    async def steer_queued_turn(self, params: TurnQueueSteerParams) -> object:
        self._require_session(params.session_id)
        command_id = f"queue-steer:{params.queue_item_id}"
        # A steer waits until the turn's pre_agent hooks are done, so it follows the
        # message they pass on and does not end with a turn they skip. It waits
        # outside the lock, so an interrupt is not held behind a hook. A turn never
        # runs its pre_agent hooks again once they are done.
        if (runtime := self._runtime) is not None:
            await runtime.wait_for_pre_agent_hooks(params.expected_turn_id)
        async with self._lifecycle_lock:
            receipt = self._turn_queue.steer_receipt(params.queue_item_id)
            if receipt is not None:
                if receipt.turn_id != params.expected_turn_id:
                    raise HarnessCommandConflictError(command_id)
                return _SessionBackendResult(
                    response=TurnQueueSteerResponse(
                        queue_item_id=receipt.queue_item_id, turn_id=receipt.turn_id
                    )
                )

            self._reject_compaction()
            active_turn_id = self.active_turn_id
            if active_turn_id != params.expected_turn_id:
                raise HarnessStaleTurnError(active_turn_id)
            runtime = self._runtime
            if runtime is None:
                self._raise_not_implemented("steer_queued_turn")
            record = self._turn_queue.require_steerable_record(params.queue_item_id)
            content = self._with_input_id(_queued_steer_content(record), command_id)
            command = RustUserMessageEvent(
                turn_id=params.expected_turn_id, content=content, mode="steer"
            )
            dumped = params.model_dump(mode="json", by_alias=True)
            # Once submission starts, finish its durable outcome even if the RPC
            # caller disconnects. Retirement and publication below contain no await.
            submission = asyncio.create_task(
                runtime.command_without_driving_actions(
                    client_command_id=command_id,
                    method="turn/queue/steer",
                    params=cast(dict[str, JsonValue], dumped),
                    command=command,
                    response_factory=lambda _transition: {
                        "queue_item_id": params.queue_item_id,
                        "turn_id": params.expected_turn_id,
                    },
                    abandon_on_restart=True,
                ),
                name=f"harness-queued-steer:{params.queue_item_id}",
            )
            cancellation: asyncio.CancelledError | None = None
            while not submission.done():
                try:
                    await asyncio.shield(submission)
                except asyncio.CancelledError as error:
                    cancellation = error
            submission.result()

            receipt = self._turn_queue.retire_steered(
                record, turn_id=params.expected_turn_id
            )
            self._publish_turn_queue_updated()
            response = _SessionBackendResult(
                response=TurnQueueSteerResponse(
                    queue_item_id=receipt.queue_item_id, turn_id=receipt.turn_id
                )
            )
            if cancellation is not None:
                raise cancellation
            return response

    async def remove_queued_turn(self, params: TurnQueueRemoveParams) -> object:
        self._require_session(params.session_id)
        async with self._lifecycle_lock:
            self._reject_compaction()
            removed = self._turn_queue.remove(params.queue_item_id)

        def after_response() -> None:
            self._publish_turn_queue_updated()
            self._schedule_turn_queue_drain()

        return _SessionBackendResult(
            response=TurnQueueRemoveResponse(),
            after_response=after_response if removed else None,
        )

    async def resume_turn_queue(
        self, params: TurnQueueResumeParams
    ) -> _SessionBackendResult:
        self._require_session(params.session_id)
        async with self._lifecycle_lock:
            self._reject_compaction()
            resumed = self._turn_queue.resume()
            # A Turn admitted ahead of the paused queue stops being the active
            # Turn as soon as its task finishes, before its terminal state
            # reaches the queue, so a resume in that window would miss it here.
            # The queue-resuming set still names that Turn until then.
            if resumed:
                self._queue_released_turn_ids.update(self._queue_resuming_turn_ids)

        def after_response() -> None:
            self._publish_turn_queue_updated()
            self._schedule_turn_queue_drain()

        return _SessionBackendResult(
            response=TurnQueueResumeResponse(),
            after_response=after_response if resumed else None,
        )

    async def _runtime_for_turn_locked(
        self, *, promotion_conflict_id: str | None = None, operation: str = "start_turn"
    ) -> DurableSessionRuntime:
        runtime = self._runtime
        if runtime is None and self._promote_on_start is not None:
            self._promotion_conflict_id = promotion_conflict_id
            binding = self._pending_plugin_binding or empty_plugin_binding()
            try:
                runtime = await asyncio.to_thread(self._promote_on_start, binding)
                self._runtime = runtime
                self._background_processes_snapshot = tuple(
                    runtime.background_processes
                )
                runtime.configure_work_state_callback(self._notify_work_state_changed)
                runtime.configure_idle_turn_starter(self._schedule_idle_turn)
                runtime.configure_model_wait_wake_source(
                    self._model_wait_woken_elsewhere
                )
                self._promote_on_start = None
                self._pending_plugin_binding = None
                self._pending_core_config = None
                pending_process = self._pending_adapter_config
                self._pending_adapter_config = None
                if pending_process is not None:
                    runtime.configure_process_config(pending_process)
                initialize_subagents = self._initialize_subagents_on_promote
                if initialize_subagents is not None:
                    await initialize_subagents(runtime)
                    self._initialize_subagents_on_promote = None
            finally:
                self._promotion_conflict_id = None
        if runtime is None:
            self._raise_not_implemented(operation)
        self._discard_on_shutdown = None
        return runtime

    async def steer_turn(
        self, params: object, *, content_meta: JsonObject | None = None
    ) -> object:
        """Steer the turn; ``content_meta`` lands on the input's first block."""
        raw = cast(Any, params)
        _required_str(raw, "session_id")
        expected_turn_id = _required_str(raw, "expected_turn_id")
        self._reject_held_turn()
        if getattr(raw, "as_context", False):
            return await self._steer_turn_with_context(raw, expected_turn_id)
        await self._wait_for_turn_in_core(expected_turn_id)
        active_turn_id = self.active_turn_id
        runtime = self._runtime
        if active_turn_id != expected_turn_id or runtime is None:
            raise HarnessStaleTurnError(active_turn_id)
        content = _rust_content_blocks(
            raw.message,
            getattr(raw, "client_user_message_id", None),
            image_source_roots=self._image_source_roots,
        )
        user_display_content = getattr(raw, "user_display_content", None)
        if user_display_content is not None:
            content = _with_content_meta(
                content,
                {
                    "vibe.userDisplayContent": user_display_content.model_dump(
                        mode="json", by_alias=True
                    )
                },
            )
        if content_meta:
            content = _with_content_meta(content, content_meta)
        if not content:
            raise ValueError(
                "Unified Harness turn/steer currently supports text input only"
            )
        idempotency_key = getattr(raw, "idempotency_key", None)
        client_command_id = idempotency_key or f"steer-{secrets.token_hex(16)}"
        command = RustUserMessageEvent(
            turn_id=expected_turn_id,
            content=self._with_input_id(content, client_command_id),
            mode="steer",
        )
        dumped = raw.model_dump(mode="json", by_alias=True, exclude_none=True)
        context = _sent_context(
            raw,
            command_id=client_command_id,
            abandon_on_restart=not idempotency_key,
            image_source_roots=self._image_source_roots,
        )
        # Hold the steer until the turn's pre_agent hooks are done, so it does not
        # end with a turn they skip; then steer the turn, or report the turn gone.
        await runtime.wait_for_pre_agent_hooks(expected_turn_id)
        if self.active_turn_id != expected_turn_id:
            raise HarnessStaleTurnError(self.active_turn_id)
        if context.entries:
            await context.add_to(runtime)
        try:
            # The turn can end while its context goes in: report it gone, so
            # the caller starts the next turn, which reads that context.
            if self.active_turn_id != expected_turn_id:
                raise HarnessStaleTurnError(self.active_turn_id)
            result = await runtime.command_without_driving_actions(
                client_command_id=client_command_id,
                method="turn/steer",
                params=cast(dict[str, JsonValue], dumped),
                command=command,
                response_factory=lambda _transition: {
                    "accepted": True,
                    "last_event_id": self._current_event_id(),
                },
                abandon_on_restart=not idempotency_key,
            )
        except HarnessStaleTurnError:
            if context.entries:
                logger.debug(
                    "A steer refused as stale left its context messages in Core"
                    " for the next Turn",
                    extra={
                        "session_id": self._session_id,
                        "context_count": len(context.entries),
                    },
                )
            raise
        return _SessionBackendResult(response=result.response)

    async def _steer_turn_with_context(self, raw: Any, expected_turn_id: str) -> object:
        """Give the Turn ``expected_turn_id`` model-only context.

        With ``extends_turn`` (context sent alone with ``message/send``), the
        context steers that running Turn, and a Turn that does not run is
        refused as stale. Without it (a ``turn/steer`` of context alone), the
        context never starts or extends a Turn: the running Turn's model reads
        it, or it waits for the next Turn's start.
        """
        content = _context_input(raw, image_source_roots=self._image_source_roots)
        if not content:
            raise ValueError("Unified Harness context steering requires content")
        extends_turn = bool(getattr(raw, "extends_turn", False))
        await self._wait_for_turn_in_core(expected_turn_id)
        runtime = self._runtime
        if runtime is None and not extends_turn:
            async with self._lifecycle_lock:
                runtime = await self._runtime_for_turn_locked(
                    promotion_conflict_id="context-injection", operation="steer_turn"
                )
        if runtime is None:
            raise HarnessStaleTurnError(self.active_turn_id)
        if not extends_turn:
            self._reject_compaction()
        idempotency_key = getattr(raw, "idempotency_key", None)
        client_command_id = idempotency_key or f"steer-{secrets.token_hex(16)}"
        if not await runtime.steer_with_context(
            expected_turn_id,
            self._with_input_id(content, client_command_id),
            extends_turn=extends_turn,
            client_command_id=client_command_id,
            params=cast(
                dict[str, JsonValue],
                raw.model_dump(mode="json", by_alias=True, exclude_none=True),
            ),
            abandon_on_restart=not idempotency_key,
        ):
            raise HarnessStaleTurnError(self.active_turn_id)
        return _SessionBackendResult(
            response={"accepted": True, "last_event_id": self._current_event_id()}
        )

    async def interrupt_turn(self, params: object) -> object:
        raw = cast(Any, params)
        _required_str(raw, "session_id")
        expected_turn_id = _required_str(raw, "expected_turn_id")
        reason = _interrupt_reason(raw)
        async with self._lifecycle_lock:
            end_held_turn = self._end_held_turn
            if self._held_turn_id is not None and end_held_turn is not None:
                await end_held_turn()
                return _SessionBackendResult(
                    response={
                        "accepted": True,
                        "last_event_id": self._current_event_id(),
                    }
                )
            runtime = self._runtime
            if runtime is not None and runtime.stranded_turn_id == expected_turn_id:
                await runtime.settle_stranded_turn()
                await runtime.hold_idle_starts()
                return _SessionBackendResult(
                    response={
                        "accepted": True,
                        "last_event_id": self._current_event_id(),
                    }
                )
            active_turn_id = self.active_turn_id or self._reserved_turn_id
            if active_turn_id != expected_turn_id:
                if runtime is not None:
                    # A stop that ends no Turn, of an idle Session or of the Turn
                    # that ended before one the Session started on its own: under
                    # ``ExperimentalIdleStarts.hold_after_stop``, what children or processes
                    # send next still waits for the user's next Turn.
                    await runtime.hold_idle_starts_for_stale_stop(expected_turn_id)
                raise HarnessStaleTurnError(active_turn_id)
            if self._running_or_scheduled_turn_id() is None:
                started_at = self._reserved_turn_started_at
                if started_at is None:
                    raise RuntimeError("Reserved turn has no start time")
                task = self._reserved_turn_task
                self._reserved_turn_task = None
                self._reserved_turn_id = None
                self._reserved_turn_started_at = None
                self._reserved_turn_settled.set()
                if task is not None and not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
                if runtime is not None:
                    # As an interrupt of a Core turn does: under
                    # ``ExperimentalIdleStarts.hold_after_stop``, what children or processes
                    # send next waits for the user's next Turn.
                    await runtime.hold_idle_starts()

                response_settled = False

                def settle_response() -> None:
                    nonlocal response_settled
                    if response_settled:
                        return
                    response_settled = True
                    # An interrupted turn admitted ahead of a paused queue holds
                    # the queue again, even if the client resumed it meanwhile.
                    holds_queue = (
                        self._turn_queue.state.paused
                        or expected_turn_id in self._queue_resuming_turn_ids
                    )
                    self._publish_reserved_turn_interrupted(
                        expected_turn_id, started_at=started_at, reason=reason
                    )
                    if not holds_queue and self._turn_queue.resume():
                        self._publish_turn_queue_updated()
                    self._schedule_turn_queue_drain()

                return _SessionBackendResult(
                    response={
                        "accepted": True,
                        "last_event_id": self._current_event_id(),
                    },
                    after_response=settle_response,
                    on_response_abandoned=settle_response,
                )
            runtime = self._runtime
            if runtime is None:
                self._raise_not_implemented("interrupt_turn")
            await self._interrupt_core_turn(runtime, expected_turn_id, reason=reason)
        return _SessionBackendResult(
            response={"accepted": True, "last_event_id": self._current_event_id()}
        )

    async def _interrupt_core_turn(
        self, runtime: DurableSessionRuntime, expected_turn_id: str, *, reason: str
    ) -> None:
        """Interrupt a Core turn, waiting briefly for a start still in flight."""
        await self._wait_for_core_turn(runtime)
        await self._cancel_active_work()
        await runtime.interrupt(expected_turn_id=expected_turn_id, reason=reason)
        await self._settle_recovery()

    async def _wait_for_core_turn(self, runtime: DurableSessionRuntime) -> None:
        """Wait until the Core holds a turn, so the interrupt is not rejected as idle.

        Returns immediately when the Core already holds a turn, the start task
        has ended, or the deadline passes.
        """
        deadline = time.monotonic() + _INTERRUPT_WAIT_FOR_CORE_TURN_SECONDS
        while runtime.inspection.active_turn_id is None:
            task = self._active_turn_task
            if task is None or task.done():
                return
            if time.monotonic() >= deadline:
                return
            await asyncio.sleep(0.01)

    async def inject_context(
        self, params: object, *, content_meta: JsonObject | None = None
    ) -> object:
        """``content_meta`` lands on the input's first block."""
        async with self._lifecycle_lock:
            return await self._inject_context(params, content_meta=content_meta)

    async def promote(self) -> bool:
        """Make an ephemeral Session durable without adding to its history.

        A Host calls this when it attaches state of its own to a Session that
        has not run a turn yet, so the Session is kept when it closes. Returns
        whether this call promoted it. A durable Session is left unchanged, and
        so is one with a reserved turn: that turn promotes it once its
        configuration is settled.
        """
        async with self._lifecycle_lock:
            if not self.ephemeral or self._reserved_turn_id is not None:
                return False
            await self._runtime_for_turn_locked(
                promotion_conflict_id="promotion", operation="promote"
            )
            return True

    async def record_host_effect(self, record: HostEffectRecord) -> object:
        """Persist one Host-authored terminal effect in public history.

        Public history never reaches the model, so a Host record preserves
        what a user saw without authoring conversation. Only terminal records
        are accepted: an in-flight effect streams through live events instead,
        keeping transient state out of the durable projection.
        """
        async with self._lifecycle_lock:
            runtime = await self._runtime_for_turn_locked(
                promotion_conflict_id="host-effect", operation="record_host_effect"
            )
            entry = cast(
                JsonObject,
                {
                    **cast(dict[str, JsonValue], record.model_dump(mode="json")),
                    "type": "effect",
                    "sessionId": self._session_id,
                    "generationStatus": "completed",
                    "relatedEntryId": None,
                },
            )
            await runtime.append_public_history_entries([entry])
            return _SessionBackendResult(
                response={"accepted": True, "last_event_id": self._current_event_id()}
            )

    async def _inject_context(
        self, params: object, *, content_meta: JsonObject | None = None
    ) -> object:
        self._reject_compaction()
        self._reject_active_turn()
        raw = cast(Any, params)
        _required_str(raw, "session_id")
        content = _rust_content_blocks(
            raw.input,
            getattr(raw, "client_user_message_id", None),
            image_source_roots=self._image_source_roots,
        )
        user_display_content = getattr(raw, "user_display_content", None)
        if user_display_content is not None:
            content = _with_content_meta(
                content,
                {
                    "vibe.userDisplayContent": user_display_content.model_dump(
                        mode="json", by_alias=True
                    )
                },
            )
        if content_meta:
            content = _with_content_meta(content, content_meta)
        if not content:
            raise ValueError("Unified Harness context injection requires content")
        if not getattr(raw, "as_message", False):
            # Model-only context: a fork rebuilding public history must not show it.
            content = _with_content_meta(content, {INJECTED_META_KEY: True})
        runtime = await self._runtime_for_turn_locked(
            promotion_conflict_id="context-injection", operation="inject_context"
        )
        dumped = raw.model_dump(mode="json", by_alias=True, exclude_none=True)
        client_command_id = f"context-{secrets.token_hex(16)}"
        await runtime.command_without_driving_actions(
            client_command_id=client_command_id,
            method="session/context/inject",
            params=cast(dict[str, JsonValue], dumped),
            command=RustContextMessageEvent(
                content=self._with_input_id(content, client_command_id)
            ),
            response_factory=lambda _transition: {},
            abandon_on_restart=True,
        )
        entries: list[JsonObject] = []
        if getattr(raw, "as_message", False):
            entry = public_message_entry(
                self._session_id,
                None,
                f"context-{secrets.token_hex(16)}",
                "user",
                content,
                _now_milliseconds(),
                "harness",
            )
            await runtime.append_public_history_entries([entry])
            entries.append(entry)
        return _SessionBackendResult(response={"entries": entries})

    async def respond_to_callback(self, params: object) -> object:
        settlement = asyncio.create_task(self._settle_callback_response(params))
        try:
            return await asyncio.shield(settlement)
        except asyncio.CancelledError:
            await settlement
            raise

    async def _settle_callback_response(self, params: object) -> object:
        result = _field(params, "result")
        callback_id = _required_str(result, "callback_id")
        cancel_turn = _approval_result_decision_type(result) == "cancel_turn"
        async with self._callback_lock:
            callback = self._open_callbacks.get(callback_id)
            if callback is not None and cancel_turn:
                # Before the answer releases the Turn's next call: it must not
                # open a prompt in the time the interrupt takes to start.
                self._approvals_closed_turn_id = _str_field(callback, "turnId")
            try:
                response = await self._respond_to_callback(params)
            except HarnessCallbackClosedError:
                # A refused answer still carries the user's request to stop.
                if callback is None or not cancel_turn:
                    raise
                response = None
        if callback is not None and cancel_turn:
            await self._interrupt_active_turn_from_callback(callback)
            if response is None:
                raise HarnessCallbackClosedError(callback_id)
            return _SessionBackendResult(
                response={"accepted": True, "last_event_id": self._current_event_id()}
            )
        return response

    async def _respond_to_callback(self, params: object) -> _SessionBackendResult:  # noqa: PLR0914 - one cohesive callback dispatch
        raw = cast(Any, params)
        result = _field(raw, "result")
        callback_id = _required_str(result, "callback_id")
        serialized_result = _json_value(result)
        accepted_result = self._callback_results.get(callback_id)
        if accepted_result is not None:
            if accepted_result != serialized_result:
                raise HarnessCallbackConflictError(callback_id)
            return _SessionBackendResult(
                response={"accepted": True, "last_event_id": self._current_event_id()}
            )
        if callback_id in self._closed_callback_ids:
            raise HarnessCallbackClosedError(callback_id)
        approval_waiter = self._approval_waiters.get(callback_id)
        user_input_waiter = self._user_input_waiters.get(callback_id)
        decision_type = _approval_result_decision_type(
            result, approval_waiting=approval_waiter is not None
        )
        grant = _approval_answer(decision_type, _approval_deny_reason(result))
        callback = self._open_callbacks.get(callback_id)
        if callback is None and approval_waiter is None and user_input_waiter is None:
            if callback_id in self._closed_callback_ids:
                raise HarnessCallbackClosedError(callback_id)
            raise HarnessCallbackNotFoundError(callback_id)
        runtime = self._runtime
        resolve_callback = getattr(runtime, "resolve_callback_durable", None)
        if resolve_callback is not None:
            raw_result = cast(Any, result)
            dumped_result = (
                raw_result.model_dump(mode="json", by_alias=True, exclude_none=True)
                if hasattr(raw_result, "model_dump")
                else result
            )
            recorded = await resolve_callback(
                callback_id,
                cast(JsonValue, dumped_result),
                failed=_field(result, "error", default=None) is not None,
            )
            if not recorded:
                # The store has no pending registration for this callback, so the
                # answer is not acted on: the callback is closed as denied, which
                # also releases the Turn waiting on it.
                self._close_callback_locally(callback_id, "Callback closed")
                raise HarnessCallbackClosedError(callback_id)
        self._approval_waiters.pop(callback_id, None)
        self._user_input_waiters.pop(callback_id, None)
        self._open_callbacks.pop(callback_id, None)
        self._callback_results[callback_id] = serialized_result
        if callback is not None:
            if _field(result, "error", default=None) is not None:
                self._closed_callback_ids.add(callback_id)
            resolved = _callback_resolved_event(callback, result)
            self._publish_event(resolved)
            await self._record_settled_user_input(resolved)
            self._publish_session_state_update()
        if approval_waiter is not None and not approval_waiter.done():
            approval_waiter.set_result(grant)
        if user_input_waiter is not None and not user_input_waiter.done():
            error = _field(result, "error", default=None)
            if error is not None:
                user_input_waiter.set_result((False, _json_value(error)))
            else:
                output = _field(result, "output")
                user_input_waiter.set_result((
                    True,
                    _json_value(_field(output, "result")),
                ))
        last_event_id = self._current_event_id()
        return _SessionBackendResult(
            response={"accepted": True, "last_event_id": last_event_id}
        )

    async def compact(self, params: object) -> object:
        # Don't let a second request wait out the first and start another summary.
        self._reject_compaction()
        async with self._command_lock:
            return await self._compact(params)

    async def _compact(self, params: object) -> object:
        self._reject_active_turn()
        runtime = self._runtime
        if runtime is None:
            self._raise_not_implemented("compact")
        raw = cast(Any, params)
        _required_str(raw, "session_id")
        instructions = getattr(raw, "extra_instructions", "")
        if not isinstance(instructions, str):
            raise ValueError("compact extra instructions must be a string")
        self._reject_compaction()
        hold = self._compaction = CompactionEvents(*self._published_state())
        # It keeps the command lock for the whole summary.
        started, self._compaction_started = self._compaction_started, asyncio.Event()
        started.set()

        def release() -> None:
            self._release_compaction(hold)

        try:
            outcome = await runtime.compact_context(
                client_command_id=f"compact-{secrets.token_hex(16)}",
                instructions=instructions,
                abandon_on_restart=True,
            )
        except BaseException:
            # No response callback will run. Don't strand a terminal update
            # already published by Core (e.g. if writing the receipt failed).
            release()
            raise
        hold.settled = True
        if hold.detached:
            release()
        if isinstance(outcome, ContextCompactionFailure):
            raise HarnessContextCompactionError(
                outcome.error.code,
                f"Context compaction failed: {outcome.error.code}",
                details=outcome.error.details,
                after_response=release,
                on_response_abandoned=release,
            )
        response = {
            "summary": outcome.summary,
            "state": published_state(self._published_state()[0]),
            "last_event_id": self._current_event_id(),
        }

        return _SessionBackendResult(
            response=response,
            after_response=release,
            on_response_abandoned=release,
            buffered_events=tuple(hold.pending),
        )

    def _drain_compaction_events(self, hold: CompactionEvents) -> None:
        pending, hold.pending = hold.pending, []
        for event in pending:
            self._emit_event(event)

    def _release_compaction(self, hold: CompactionEvents) -> None:
        if self._compaction is not hold:
            return
        self._compaction = None
        self._drain_compaction_events(hold)
        # A child's result or a process end while compacting may owe a Turn.
        self._schedule_idle_turn_if_owed()

    def _reject_compaction(self) -> None:
        if self._compaction is not None:
            raise HarnessTurnConflictError("context-compaction")

    def _held_generation_for_host(self) -> HeldGeneration | None:
        """The load this session's lease holds, read from memory; None while
        the session is not stored (ephemeral until promoted) or holds no load.
        """
        runtime = self._runtime
        if runtime is None or self.ephemeral:
            return None
        return runtime.held_generation()

    def _take_execution_metadata(
        self, entry_id: str
    ) -> tuple[str | None, int | None, int | None] | None:
        return self._execution_metadata.pop(entry_id, None)

    def _runtime_for_host(self) -> DurableSessionRuntime:
        runtime = self._runtime
        if runtime is None:
            self._raise_not_implemented("child Runtime access")
        return runtime

    def _detach_lease_for_tree_deletion(self) -> SessionLease:
        lease = self._lease
        if lease is None:
            raise RuntimeError("Session has no attached lease for tree deletion")
        self._lease = None
        return lease

    def _unsaved_listing_metadata(self) -> SessionMetadataV1 | None:
        """The metadata an unsaved session lists under once it accepted a turn:
        a first turn waiting on a new worktree saves it only after the setup.
        A copy: the listing reads it in a worker thread while the setup moves
        the session to its worktree.
        """
        metadata = self._session_metadata
        if not self.ephemeral or self._reserved_turn_id is None or metadata is None:
            return None
        return metadata.model_copy(deep=True)

    def _listing_for_host(self) -> tuple[PublicSession, DurableSessionRuntime | None]:
        # Not copied: a published state is replaced, never mutated in place.
        state, _watermark = self._current_state_and_watermark()
        return state.session, self._runtime

    def _state_for_host(self) -> PublicSessionState:
        state, _watermark = self._current_state_and_watermark()
        return state.model_copy(deep=True)

    async def _restore_child_execution(
        self,
        *,
        start_new_actions: bool,
        once_idle: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        # ``once_idle`` runs where Core has settled on the configuration this bind
        # restored: anything published before that is replaced by the deferred set
        # the settle adopts.
        runtime = self._runtime_for_host()
        inspection = runtime.inspection
        if inspection.status != "running" or inspection.active_turn_id is None:
            await runtime.adopt_restored_configuration()
            if once_idle is not None:
                await once_idle()
            return
        if self._active_turn_task is not None and not self._active_turn_task.done():
            return
        event = self._turn_terminal_events.setdefault(
            inspection.active_turn_id, asyncio.Event()
        )
        if once_idle is None:
            once_idle = self._restored_once_idle
        if not start_new_actions:
            # A later open of this live child starts the recovery.
            self._restored_once_idle = once_idle
            return
        self._restored_once_idle = None

        async def run() -> None:
            # Released once the child is fully restored, its integration tools
            # published, and also when cancelled before that: nothing else
            # would release a message waiting on this Turn.
            try:
                await runtime.recover()
                if once_idle is not None:
                    await once_idle()
            finally:
                runtime.release_restored_actions()

        self._track_turn_task(inspection.active_turn_id, run(), event)
        self._restored_turn = True

    async def _start_parent_turn(
        self,
        *,
        parent_session_id: str,
        message: str,
        target: SpawnTarget,
        operation_key: str,
    ) -> None:
        runtime = self._runtime_for_host()
        # A stranded turn still shows Core running. Settled first, a retried
        # start finds its turn failed instead of reporting it already running.
        await runtime.settle_stranded_turn()
        inspection = runtime.inspection
        if inspection.status == "running":
            if inspection.active_turn_id != target.command.turn_id:
                raise HarnessTurnConflictError(inspection.active_turn_id or "unknown")
            return
        await self._take_inherited_client_tools()
        command = RustUserMessageEvent(
            turn_id=target.command.turn_id,
            content=self._with_input_id(
                [RustTextContentBlock(text=message)], target.child_command_id
            ),
            mode="queue",
        )
        result = await runtime.command_without_driving_actions(
            client_command_id=target.child_command_id,
            method="parent/turn/start",
            params={"message": message, "turn_id": target.command.turn_id},
            command=command,
            response_factory=lambda _transition: {},
            abandon_on_restart=False,
        )
        await self._record_parent_command(parent_session_id, operation_key, target)
        if result.transition is not None and result.transition.actions:
            event = self._turn_terminal_events.setdefault(
                target.command.turn_id, asyncio.Event()
            )
            self._track_turn_task(
                target.command.turn_id,
                runtime.drive_transition(result.transition),
                event,
            )

    async def _send_parent_message(
        self,
        *,
        parent_session_id: str,
        message: str,
        known_generation: ChildGenerationRef,
        operation_key: str,
        content_meta: JsonObject | None = None,
    ) -> SendStartTarget | SendSteerTarget:
        runtime = self._runtime_for_host()
        # Only restore can block: the controller's send locks waited out the hooks.
        await self._wait_until_takes_messages()
        # Settled before steer or start is chosen: a steer picked for a stranded
        # turn would reach a Core that admission has just made idle.
        await runtime.settle_stranded_turn()
        content: list[RustContentBlock] = [
            RustTextContentBlock(text=message).model_copy(update={"meta": content_meta})
        ]
        inspection = runtime.inspection
        if inspection.status == "running":
            if inspection.active_turn_id != known_generation.turn_id:
                raise HarnessStaleTurnError(inspection.active_turn_id)
            target: SendStartTarget | SendSteerTarget = SendSteerTarget(
                command=known_generation, child_command_id=f"{operation_key}:steer"
            )
            command = RustUserMessageEvent(
                turn_id=known_generation.turn_id,
                content=self._with_input_id(content, target.child_command_id),
                mode="steer",
            )
            method = "parent/turn/steer"
        else:
            await self._take_inherited_client_tools()
            generation = known_generation.generation + 1
            command_ref = ChildGenerationRef(
                generation=generation, turn_id=f"{self._session_id}:turn:{generation}"
            )
            target = SendStartTarget(
                command=command_ref, child_command_id=f"{operation_key}:start"
            )
            command = RustUserMessageEvent(
                turn_id=command_ref.turn_id,
                content=self._with_input_id(content, target.child_command_id),
                mode="queue",
            )
            method = "parent/turn/start"
        result = await runtime.command_without_driving_actions(
            client_command_id=target.child_command_id,
            method=method,
            params={"message": message, "turn_id": target.command.turn_id},
            command=command,
            response_factory=lambda _transition: {},
            abandon_on_restart=False,
        )
        await self._record_parent_command(parent_session_id, operation_key, target)
        if result.transition is not None and result.transition.actions:
            event = self._turn_terminal_events.setdefault(
                target.command.turn_id, asyncio.Event()
            )
            self._track_turn_task(
                target.command.turn_id,
                runtime.drive_transition(result.transition),
                event,
            )
        return target

    def _schedule_idle_turn_if_owed(self) -> None:
        """Start the Turn the Runtime holds input for, as after a restore."""
        runtime = self._runtime
        if runtime is not None and runtime.waits_with_input:
            self._schedule_idle_turn()

    def _schedule_idle_turn(self) -> None:
        """Start a Turn for input the Runtime admitted while Core was idle.

        Called by the Runtime under its lock, so the start runs later, through
        the same turn admission as a user's Turn.
        """
        if self._closed:
            return
        task = asyncio.create_task(self._start_idle_turn())
        self._idle_turn_start_tasks.add(task)
        task.add_done_callback(self._idle_turn_start_tasks.discard)

    async def _start_idle_turn(self) -> None:
        """Reserve and run a Turn whose input is what Core holds, with no user message.

        A Turn that runs, is reserved or waits in the queue takes that input
        instead, so nothing starts; the Runtime also starts nothing once a Turn
        took the input meanwhile.
        """
        async with self._locked_turn_start():
            runtime = self._runtime
            if (
                runtime is None
                or self._closed
                or self._compaction is not None
                or self._promotion_conflict_id is not None
            ):
                return
            if self.turn_waits or not runtime.waits_with_input:
                # A Turn that has not reached Core yet, or a queued one, takes
                # the input. The Turn Core just ended does not: once its task
                # finishes, ``_clear_finished_turn_task`` asks again.
                return
            # Settled before the turn is reserved, as for a started turn: the
            # stranded turn's failure published from inside this turn's task
            # would read as this turn ending.
            await runtime.settle_stranded_turn()
            turn_id = f"turn-{secrets.token_hex(16)}"
            admitted = asyncio.get_running_loop().create_future()

            def admit() -> None:
                if not admitted.done():
                    admitted.set_result(None)

            self._track_turn_task(
                turn_id,
                runtime.start_idle_turn(turn_id=turn_id, on_admitted=admit),
                admitted=admitted,
            )

    def _with_input_id(
        self, content: list[RustContentBlock], client_command_id: str
    ) -> list[RustContentBlock]:
        """``content`` with the id Core keeps it by, which a loop the agent
        creates under it names as its request (see ``judged_request``). Made
        from the command's id, so a retry of the same command keeps it.
        """
        return _with_input_id(content, self._session_id, client_command_id)

    def _pending_model_input(self) -> Sequence[RustMessage]:
        """What Core admitted to the running Turn that the model has not seen."""
        runtime = self._runtime
        return () if runtime is None else runtime.pending_model_input()

    def request_in_force(self) -> RequestInForce | None:
        """What smart approve judges this session's calls against now."""
        if self._action_adapter is None:
            return None
        return self._action_adapter.request_in_force()

    async def _wait_until_takes_messages(self) -> None:
        """Wait for restore recovery, then for the active Turn's pre_agent hooks."""
        # Until recovery resolves what the stop cut, a restored Turn may still be
        # about to fail, and would drop a message steered into it.
        runtime = self._runtime_for_host()
        if self._restored_turn:
            await runtime.wait_for_restored_actions()
        # A message steered into the Turn while its pre_agent hooks run would end
        # with the Turn if they skip it.
        if (turn_id := self.active_turn_id) is not None:
            await runtime.wait_for_pre_agent_hooks(turn_id)

    async def _runs_pre_agent_hooks(self) -> bool:
        turn_id = self.active_turn_id
        return (
            turn_id is not None
            and await self._runtime_for_host().runs_pre_agent_hooks(turn_id)
        )

    async def _interrupt_parent_turn(
        self,
        *,
        parent_session_id: str,
        target: InterruptTarget | CloseRunningTarget,
        operation_key: str,
        reason: str = "interrupted by parent",
    ) -> None:
        runtime = self._runtime_for_host()
        inspection = runtime.inspection
        if inspection.status == "running":
            if inspection.active_turn_id != target.command.turn_id:
                raise HarnessStaleTurnError(inspection.active_turn_id)
            await self._cancel_active_work()
            await runtime.interrupt(
                expected_turn_id=target.command.turn_id, reason=reason
            )
        elif inspection.last_turn_id != target.command.turn_id:
            raise HarnessStaleTurnError(inspection.active_turn_id)
        await self._record_parent_command(parent_session_id, operation_key, target)
        self._turn_terminal_events.setdefault(
            target.command.turn_id, asyncio.Event()
        ).set()

    async def _acknowledge_parent_command(self, operation_key: str) -> None:
        runtime = self._runtime_for_host()

        def acknowledge(state: RuntimeStateV3) -> RuntimeStateV3:
            receipts = dict(state.parent_command_receipts)
            if receipts.pop(operation_key, None) is None:
                return state
            return state.model_copy(
                update={"parent_command_receipts": dict(sorted(receipts.items()))}
            )

        await runtime.update_runtime_state(acknowledge)

    def _parent_turn_phase(
        self, state: PublicSessionState, turn_id: str
    ) -> Literal["running", "ended", "gone"]:
        turn = state.latest_turn
        if turn is not None and turn.id == turn_id:
            return "running" if turn.status == "in_progress" else "ended"
        # Core publishes a Turn only once its pre_agent hooks are done.
        return "running" if self.active_turn_id == turn_id else "gone"

    async def _wait_for_parent_turn(self, turn_id: str) -> PublicSessionState:
        state, _watermark = self._current_state_and_watermark()
        while self._parent_turn_phase(state, turn_id) != "ended":
            event = self._turn_terminal_events.setdefault(turn_id, asyncio.Event())
            await event.wait()
            state, _watermark = self._current_state_and_watermark()
            phase = self._parent_turn_phase(state, turn_id)
            if phase == "gone":
                raise RuntimeError("child Turn terminated without a public outcome")
            if phase == "running":
                # An interrupt cancels the Turn's task, which fires this event,
                # before Core records the Turn as interrupted: wait for the
                # Turn's terminal state to be published.
                if self._turn_terminal_events.get(turn_id) is event:
                    del self._turn_terminal_events[turn_id]
        return state

    async def _record_parent_command(
        self,
        parent_session_id: str,
        operation_key: str,
        target: SpawnTarget
        | SendStartTarget
        | SendSteerTarget
        | InterruptTarget
        | CloseRunningTarget,
    ) -> None:
        runtime = self._runtime_for_host()
        receipt = ParentOriginatedChildCommandReceipt(
            operation_key=operation_key,
            parent_session_id=parent_session_id,
            target=target,
            result=ChildCommandResult(turn_id=target.command.turn_id),
        )

        def record(state: RuntimeStateV3) -> RuntimeStateV3:
            existing = state.parent_command_receipts.get(operation_key)
            if existing is not None:
                if existing != receipt:
                    raise ValueError("parent command receipt conflicts with its replay")
                return state
            receipts = {**state.parent_command_receipts, operation_key: receipt}
            return state.model_copy(
                update={"parent_command_receipts": dict(sorted(receipts.items()))}
            )

        await runtime.update_runtime_state(record)

    def _track_turn_task(
        self,
        turn_id: str,
        awaitable: Awaitable[object],
        terminal_event: asyncio.Event | None = None,
        *,
        admitted: asyncio.Future[None] | None = None,
    ) -> None:
        """Run ``awaitable`` as the reserved Turn ``turn_id``.

        With ``admitted``, ``wait_for_turn_admission`` waits until it is set,
        or the task ended.
        """

        async def run() -> None:
            await awaitable

        task = asyncio.create_task(run())
        self._reserved_turn_id = turn_id
        self._active_turn_task = task
        self._turn_tasks.add(task)
        self._turn_task_ids[task] = turn_id
        if terminal_event is not None:
            self._turn_terminal_events[turn_id] = terminal_event
        if admitted is not None:
            self._turn_admissions[turn_id] = admitted

            def forget_admission(_task: asyncio.Task[None]) -> None:
                if not admitted.done():
                    admitted.set_result(None)
                if self._turn_admissions.get(turn_id) is admitted:
                    del self._turn_admissions[turn_id]

            task.add_done_callback(forget_admission)
        task.add_done_callback(self._clear_finished_turn_task)

    async def _guard_plugin_rewrite(self) -> PluginLockV1:
        """Refuse a re-pin before one is prepared, and report the lock in force.

        Every rejection ``_rewrite_plugins`` makes, made early. Preparing the
        replacement set binds it live, so a request this session was always
        going to refuse must be refused before the caller prepares anything.
        """
        self._reject_active_turn()
        if self._runtime is None:
            if self._promote_on_start is None:
                self._raise_not_implemented("plugin re-pin")
            binding = self._pending_plugin_binding or empty_plugin_binding()
            return binding.lock
        return await self._runtime.guard_plugin_rewrite()

    async def _guard_relocation(self) -> PluginLockV1:
        """Reject a move before its destination plugins are materialized."""
        await self._wait_for_ended_turns()
        async with self._lifecycle_lock:
            self._reject_compaction()
            self._reject_relocation_while_busy()
            if self._runtime is None:
                binding = self._pending_plugin_binding or empty_plugin_binding()
                return binding.lock
            return self._runtime.runtime_state.plugin_lock

    async def _rewrite_plugins(
        self,
        *,
        plugins: SessionPluginBinding,
        config: RustHarnessConfig,
        subagents: ResolvedSubagentConfiguration | None = None,
    ) -> None:
        """Swap an idle session onto an already-bound plugin set.

        Private on purpose. The Vibe port is the four-method seam; a re-pin
        reaches the session through the Host that owns the store, the same way
        approvals and event publishing already do.

        Idle-only, and it says so with the same typed conflict a second
        ``turn/start`` gets. Swapping the Core's tool catalogue under a running
        Turn would change the tools mid-decision, and the Runtime's own
        rejection for that is an untyped ``RuntimeError`` a caller cannot act
        on, so the check belongs here where the active turn is known. The check
        repeats ``_guard_plugin_rewrite`` because a turn can start in between.
        """
        self._reject_active_turn()
        if self._runtime is None:
            if self._promote_on_start is None:
                self._raise_not_implemented("plugin re-pin")
            # The whole binding, not a reconstruction from ``config.plugins``: the
            # agent profiles are not in the Core config, and promote needs them.
            self._pending_plugin_binding = plugins
            return
        await self._runtime.rewrite_plugins(
            plugin_lock=plugins.lock,
            config=self._client_tools.over_config(config),
            subagents=subagents,
        )
        # Once Core holds the new plugins: a failed re-pin keeps the earlier ones.
        self._client_tools.withhold(config)

    async def shutdown(self) -> None:  # noqa: PLR0912, PLR0915 - tears every subsystem down in order
        if self._closed:
            return
        self._closed = True
        if self._runtime is not None:
            self._runtime.closing = True
        reserved_task = self._reserved_turn_task
        self._reserved_turn_task = None
        self._reserved_turn_id = None
        self._reserved_turn_started_at = None
        self._reserved_turn_settled.set()
        self._compaction = None
        errors: list[BaseException] = []
        cancelled: asyncio.CancelledError | None = None
        try:
            await self._wait_for_off_loop_work()
        except asyncio.CancelledError as error:
            cancelled = error
        try:
            if reserved_task is not None and not reserved_task.done():
                reserved_task.cancel()
                with suppress(asyncio.CancelledError):
                    await reserved_task
            await self._cancel_queue_drain_task()
            await self._cancel_active_work(keep_open=True)
            await self._settle_inactive_turn_tasks()
            await self._cancel_recovery_settlement()
            await self.drop_workspace_move()
        except BaseException as exc:
            errors.append(exc)
        runtime = self._runtime
        if runtime is not None:
            try:
                await runtime.close()
            except BaseException as exc:
                errors.append(exc)
            finally:
                # Runtime.close() persists terminal process states and notifies
                # this session. Keep it attached until then so the final public
                # snapshot records completed, stopped, or orphaned processes.
                self._runtime = None
                self._action_adapter = None
        mcp_runtime = self._mcp_runtime
        self._mcp_runtime = None
        if mcp_runtime is not None:
            try:
                await mcp_runtime.aclose()
            except BaseException as exc:
                errors.append(exc)
        connector_runtime = self._connector_runtime
        self._connector_runtime = None
        if connector_runtime is not None:
            try:
                await connector_runtime.aclose()
            except BaseException as exc:
                errors.append(exc)
        self._client_tools.own_tool_groups = None
        self._client_tools.integration_group_names = _no_names
        release_plugins = self._release_plugins
        self._release_plugins = None
        if release_plugins is not None:
            # After the runtime so nothing is mid tool call, before the lease
            # so the next opener never races a half-closed MCP child.
            try:
                await release_plugins()
            except BaseException as exc:
                errors.append(exc)
        discard_on_shutdown = self._discard_on_shutdown
        if discard_on_shutdown is not None:
            try:
                await asyncio.to_thread(discard_on_shutdown, self._session_id)
                self._discard_on_shutdown = None
            except BaseException as exc:
                errors.append(exc)
        lease = self._lease
        self._lease = None
        if lease is not None:
            try:
                await asyncio.to_thread(lease.release)
            except BaseException as exc:
                errors.append(exc)
        on_shutdown = self._on_shutdown
        self._on_shutdown = None
        if on_shutdown is not None:
            try:
                on_shutdown(self._session_id)
            except BaseException as exc:
                errors.append(exc)
        self._event_subscriptions.close()
        self._event_observers.clear()
        self._notice_blind_observers.clear()
        if cancelled is not None:
            for error in errors:
                cancelled.add_note(f"Shutting down also failed: {error!r}")
            raise cancelled
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup(
                "Failed to shut down Unified Harness session", errors
            )

    def _publish_event(
        self, event: JsonObject, *, settles_turn_task: bool = True
    ) -> None:
        held = self._notices_before_subscriber
        if (
            event.get("type") == "notice"
            and held is not None
            and self._event_observers.keys() <= self._notice_blind_observers
        ):
            if len(held) < _NOTICES_HELD_BEFORE_SUBSCRIBER:
                held.append(event)
            return
        terminal = _terminal_turn(event)
        if terminal is not None and settles_turn_task:
            turn_id, _status = terminal
            self._settling_turn_tasks.update(
                task
                for task, task_turn_id in self._turn_task_ids.items()
                if task_turn_id == turn_id and not task.done()
            )
        published = self._with_next_event_id(event)
        self._reconcile_active_turn_from_event(published)
        # Stamped after reconciliation: a terminal status retires the retry, and
        # the event carrying that status is the one that must report it gone.
        self._emit_event(self._with_harness_owned_state(published))
        if terminal is not None:
            # Every way a Turn ends publishes its terminal state here, so a
            # waiter for the Turn's outcome wakes however it was stopped.
            waiter = self._turn_terminal_events.get(terminal[0])
            if waiter is not None:
                waiter.set()
            self._handle_terminal_turn(*terminal)

    def _publish_held_notices(self) -> None:
        held, self._notices_before_subscriber = self._notices_before_subscriber, None
        for notice in held or ():
            self._publish_event(notice)

    def _publish_sequenced_event(self, event: JsonObject) -> None:
        self._emit_event(
            self._with_harness_owned_state(self._with_next_event_id(event))
        )

    def _schedule_turn(
        self,
        runtime: DurableSessionRuntime,
        payload: _TurnStartPayload,
        *,
        queue_item_id: str | None = None,
        context: _TurnContext | None = None,
        accepted_public_history_entries: tuple[JsonObject, ...] = (),
    ) -> None:
        admitted = asyncio.get_running_loop().create_future()

        def admit() -> None:
            if not admitted.done():
                admitted.set_result(None)

        content = self._with_input_id(list(payload.content), payload.client_command_id)

        async def run() -> None:
            if context is not None:
                await context.add_to(runtime)
            if not payload.content:
                return
            await runtime.command(
                client_command_id=payload.client_command_id,
                method="turn/start",
                params=payload.params,
                command=(
                    RustContextInputEvent(
                        turn_id=payload.turn_id, content=content, mode="queue"
                    )
                    if payload.as_context
                    else RustUserMessageEvent(
                        turn_id=payload.turn_id, content=content, mode="queue"
                    )
                ),
                response_factory=turn_start_response,
                accepted_public_history_entries=accepted_public_history_entries,
                abandon_on_restart=payload.abandon_on_restart,
                on_admitted=admit,
            )

        def forget_admission(_task: asyncio.Task[None]) -> None:
            admit()
            if self._turn_admissions.get(payload.turn_id) is admitted:
                del self._turn_admissions[payload.turn_id]

        task = asyncio.create_task(run())
        self._reserved_turn_id = payload.turn_id
        self._active_queue_item_id = queue_item_id
        self._active_turn_task = task
        self._turn_tasks.add(task)
        self._turn_task_ids[task] = payload.turn_id
        self._turn_admissions[payload.turn_id] = admitted
        task.add_done_callback(forget_admission)
        task.add_done_callback(self._clear_finished_turn_task)

    async def _wait_for_turn_in_core(self, turn_id: str) -> None:
        """Wait until a reserved or scheduled turn is in Core, or has ended.

        A deferred turn first waits out its preparation, which ends when it is
        interrupted or the session shuts down, then its admission to Core.
        Raises ``HarnessStaleTurnError`` when the session closed meanwhile.
        """
        if self._reserved_turn_id == turn_id:
            await self.wait_for_reserved_turn()
        runtime = self._runtime
        if runtime is None or runtime.inspection.active_turn_id != turn_id:
            await self.wait_for_turn_admission(turn_id)
        if self._closed:
            raise HarnessStaleTurnError(self.active_turn_id)

    async def wait_for_turn_admission(self, turn_id: str) -> None:
        """Wait until Core accepted a scheduled turn, or the turn ended.

        A turn start replies before its turn reaches Core. Once this returns,
        the turn is in the published state, unless it already ended.
        """
        admitted = self._turn_admissions.get(turn_id)
        if admitted is not None:
            await asyncio.shield(admitted)

    def _schedule_turn_queue_drain(self) -> None:
        if (
            self._closed
            or self._reserved_turn_id is not None
            or self.active_turn_id is not None
        ):
            self._schedule_waiting_turn_steer()
            return
        existing = self._queue_drain_task
        if existing is not None and not existing.done():
            return
        task = asyncio.create_task(self._drain_turn_queue())
        self._queue_drain_task = task
        task.add_done_callback(self._turn_queue_drain_finished)

    def _waiting_turn_steer_target(self) -> tuple[str, str] | None:
        """The active Turn and the queued item that should join it, if any.

        A Turn whose model only waits cannot reach its end on its own soon, so
        queued user input joins it instead of waiting for the Turn to finish.
        """
        runtime = self._runtime
        if self._closed or runtime is None or not runtime.model_wait_in_progress:
            return None
        if self._compaction is not None:
            return None
        turn_id = self.active_turn_id
        record = self._turn_queue.peek_next()
        if turn_id is None or record is None:
            return None
        if any(entry.role == "context" for entry in record.prepared_entries):
            return None
        return turn_id, record.queued_turn.id

    def _schedule_waiting_turn_steer(self) -> None:
        if self._waiting_turn_steer_target() is None:
            return
        existing = self._waiting_turn_steer_task
        if existing is not None and not existing.done():
            return
        task = asyncio.create_task(
            self._steer_queue_into_waiting_turn(),
            name=f"harness-waiting-turn-steer:{self._session_id}",
        )
        self._waiting_turn_steer_task = task
        task.add_done_callback(self._waiting_turn_steer_finished)

    async def _steer_queue_into_waiting_turn(self) -> None:
        target = self._waiting_turn_steer_target()
        if target is None:
            return
        turn_id, queue_item_id = target
        try:
            await self.steer_queued_turn(
                TurnQueueSteerParams(
                    session_id=self._session_id,
                    queue_item_id=queue_item_id,
                    expected_turn_id=turn_id,
                )
            )
        except (
            HarnessStaleTurnError,
            HarnessTurnConflictError,
            HarnessTurnQueueEditConflictError,
            HarnessTurnQueueItemNotFoundError,
        ):
            # The Turn ended, compaction began, or the user took the item back
            # meanwhile: the queue keeps its ordinary behavior.
            return
        if (steered := self._on_waiting_turn_steered) is not None:
            steered()

    def _waiting_turn_steer_finished(self, task: asyncio.Task[None]) -> None:
        if self._waiting_turn_steer_task is task:
            self._waiting_turn_steer_task = None
        if task.cancelled():
            return
        if error := task.exception():
            logger.warning(
                "Steering queued input into a waiting turn failed",
                extra={"harness_backend": "unified", "session_id": self._session_id},
                exc_info=error,
            )
            return
        # The wait wakes and later waits again; a still-queued item then joins.
        self._schedule_waiting_turn_steer()

    async def _settle_turn_configuration(self) -> None:
        """Let the Host land configuration it parked, before a turn opens on it.

        Every turn passes here: a queued turn is promoted by this Session and
        never reaches ``start_turn``, so asking in one place is what keeps the
        two admissions honest. Awaited outside the lifecycle lock, which
        settling takes itself.
        """
        await self._settle_recovery()
        await self._settle_workspace_move()
        settle = self._settle_configuration
        if settle is not None:
            await settle()
        await self._publish_deferred_integration_snapshots()

    async def _publish_deferred_integration_snapshots(self) -> None:
        """Hand Core the provided-tool routes a running turn withdrew.

        Skipped while a turn is in flight, since Core still rejects the
        capability reconfigure; the next boundary publishes instead. A failure
        is logged rather than raised: dispatch already applies the withdrawn
        routes, so the advertised catalog lagging must not refuse a turn.
        """
        if self.active_turn_id is not None:
            return
        for runtime in (self._mcp_runtime, self._connector_runtime):
            if runtime is None:
                continue
            try:
                await runtime.publish_deferred_snapshot()
            except Exception:
                logger.warning(
                    "Publishing deferred provided-tool routes failed",
                    extra={
                        "harness_backend": "unified",
                        "session_id": self._session_id,
                    },
                    exc_info=True,
                )

    async def _drain_turn_queue(self) -> None:
        try:
            async with self._locked_turn_start():
                if (
                    self._closed
                    or self._reserved_turn_id is not None
                    or self.active_turn_id is not None
                ):
                    return
                record = self._turn_queue.peek_next()
                if record is None:
                    return
                runtime = self._runtime
                if runtime is None:
                    runtime = await self._runtime_for_turn_locked(
                        operation="enqueue_turn"
                    )
                await runtime.settle_stranded_turn()
                record = self._turn_queue.pop_next()
                if record is None:
                    return
                self._publish_turn_queue_updated()
                self._start_queued_turn(runtime, record)
        except Exception:
            # Nothing drains a queue again after a failed promotion, and the
            # failure is often the one that ended the last turn: a disk still
            # full when that turn's failure, or the configuration parked
            # behind it, is written. Paused, the follow-up waits for the
            # client to resume it once the cause is gone.
            if self._turn_queue.pause():
                self._publish_turn_queue_updated()
            raise

    def _start_queued_turn(
        self, runtime: DurableSessionRuntime, record: QueuedTurnRecord
    ) -> None:
        queue_item_id = record.queued_turn.id
        turn_id = f"turn-{secrets.token_hex(16)}"
        context_entries = tuple(
            entry for entry in record.prepared_entries if entry.role == "context"
        )
        user_entry = next(
            (entry for entry in record.prepared_entries if entry.role == "user"), None
        )
        content = list(user_entry.content) if user_entry is not None else []
        if content:
            content = _with_content_meta(content, {"vibe_queue_item_id": queue_item_id})
        dumped = record.params.model_dump(mode="json", by_alias=True, exclude_none=True)
        payload = _TurnStartPayload(
            turn_id=turn_id,
            content=content,
            client_command_id=f"queue-{queue_item_id}",
            params=cast(dict[str, JsonValue], dumped),
            abandon_on_restart=True,
        )
        self._schedule_turn(
            runtime,
            payload,
            queue_item_id=queue_item_id,
            context=_TurnContext(
                entries=context_entries,
                # A queued Turn's context commands save the Turn's params, as
                # they always have: a queue item whose context went in before a
                # restart replays them.
                saved_params=(payload.params,) * len(context_entries),
                command_id=payload.client_command_id,
                session_id=_required_str(record.params, "session_id"),
                abandon_on_restart=payload.abandon_on_restart,
            ),
        )

    def _turn_queue_drain_finished(self, task: asyncio.Task[None]) -> None:
        if self._queue_drain_task is task:
            self._queue_drain_task = None
        if task.cancelled():
            return
        if error := task.exception():
            asyncio.get_running_loop().call_exception_handler({
                "message": "Unified Harness turn queue drain failed",
                "exception": error,
                "task": task,
            })

    def _publish_turn_queue_updated(self) -> None:
        state, _watermark = self._current_state_and_watermark()
        event = SessionEvent(
            event_id=str(self._next_event_id()),
            emitted_at=_now_milliseconds(),
            session_id=self._session_id,
            root_session_id=state.session.root_session_id,
            payload=TurnQueueUpdatedEvent(queue=self.turn_queue),
        )
        self._emit_event(cast(JsonObject, event.model_dump(mode="json", by_alias=True)))

    def _handle_terminal_turn(self, turn_id: str, status: str) -> None:
        if turn_id in self._queue_terminal_turn_ids:
            return
        self._queue_terminal_turn_ids.add(turn_id)
        resumes_queue = turn_id in self._queue_resuming_turn_ids
        self._queue_resuming_turn_ids.discard(turn_id)
        released_during_turn = turn_id in self._queue_released_turn_ids
        self._queue_released_turn_ids.discard(turn_id)
        # A client resume during a turn admitted ahead of the queue outlives the
        # turn's failure; an interrupt is the user's latest stop and holds the
        # queue again.
        if status == "failed" and released_during_turn:
            self._schedule_turn_queue_drain()
            return
        if status in {"failed", "interrupted"}:
            if self._turn_queue.pause():
                self._publish_turn_queue_updated()
            return
        if resumes_queue and self._turn_queue.resume():
            self._publish_turn_queue_updated()
        self._schedule_turn_queue_drain()

    def _emit_event(self, event: JsonObject) -> None:
        events = [event]
        if (hold := self._compaction) is not None and not hold.detached:
            events = hold.hold(
                event,
                next_id=self._next_event_id,
                current=lambda: self._published_state()[0],
            )
        for visible in events:
            self._event_subscriptions.publish(visible)
            for observer in tuple(self._event_observers.values()):
                observer(visible)

    async def _request_approval(
        self,
        action: RustRuntimeBuiltinToolCallAction | RustProvidedToolCallAction,
        reason: str | None = None,
        required_permissions: tuple[JsonObject, ...] = (),
        *,
        can_remember: bool = True,
        gate: ApprovalGate = "ask",
    ) -> ApprovalAnswer:
        # Checked and its waiter registered with no await in between, so an
        # interrupt either releases the waiter or refuses the call here.
        if action.turn_id == self._approvals_closed_turn_id:
            return ApprovalGrant.DENY
        future = asyncio.get_running_loop().create_future()
        state = self._current_state_and_watermark()[0]
        runtime = self._runtime
        pending_approval = getattr(runtime, "pending_approval", None)
        reopened = pending_approval(action) if pending_approval is not None else None
        # Asked again after a restart: under its stored id, as the gate asks now.
        callback = _approval_callback(
            session_id=self._session_id,
            callback_id=(
                _required_str(reopened, "callbackId")
                if reopened is not None
                else _unique_callback_id("approval", action.call_id)
            ),
            action=action,
            created_at=_now_milliseconds(),
            input_entry_id=_turn_input_entry_id(state.latest_turn, action.turn_id),
            reason=reason,
            required_permissions=required_permissions,
            can_remember=can_remember,
            gate=gate,
            related_entry_id=effect_entry_id(
                state.history.entries, action.action_id, action.turn_id
            ),
        )
        callback_id = _required_str(callback, "callbackId")
        self._approval_waiters[callback_id] = future
        try:
            await self._open_callback_once_stored(
                runtime,
                callback_id,
                "approval",
                callback,
                future,
                stored=reopened is not None,
            )
            return await future
        finally:
            self._approval_waiters.pop(callback_id, None)
            if self._open_callbacks.pop(callback_id, None) is not None:
                self._publish_session_state_update()

    async def _open_callback_once_stored[T](
        self,
        runtime: object,
        callback_id: str,
        kind: Literal["approval", "user_input"],
        callback: JsonObject,
        waiter: asyncio.Future[T],
        *,
        stored: bool,
    ) -> None:
        """Store a new callback, then show it to clients.

        Shown only once the store holds it: a client may have shown the
        callback to the user, so a crash from then on must leave it for the
        resumed Turn to ask again under the same ID. Held under the callback
        lock, as answering and closing are, so an interrupt closes a callback
        only once it is both stored and shown. A waiter an interrupt already
        released is not stored. A cancelled Turn still waits for the write, so
        the lock is released only once the write has ended.
        """
        async with self._callback_lock:
            if waiter.done():
                return
            register_callback = getattr(runtime, "register_callback_durable", None)
            if not stored and register_callback is not None:
                write = asyncio.create_task(
                    register_callback(callback_id, kind, callback)
                )
                try:
                    await asyncio.shield(write)
                except asyncio.CancelledError:
                    await write
                    raise
            self._open_callbacks[callback_id] = callback
            self._publish_event({"type": "callback_requested", "callback": callback})
            self._publish_session_state_update()

    async def _close_stored_user_input(
        self, action: RustProvidedToolCallAction
    ) -> None:
        """Close the ``user_input`` callback a stopped Turn stored for ``action``'s question.

        A Session the Session API serves asks the question again as a
        ``client_tool`` callback, so the stored one would stay pending and keep
        the Session from going quiescent.
        """
        runtime = self._runtime
        pending_user_question = getattr(runtime, "pending_user_question", None)
        resolve_callback = getattr(runtime, "resolve_callback_durable", None)
        if pending_user_question is None or resolve_callback is None:
            return
        stored = pending_user_question(action)
        if stored is None:
            return
        await resolve_callback(
            _required_str(stored, "callbackId"),
            {
                "code": "callback_closed",
                "message": "Question asked again through the Session API",
            },
            failed=True,
        )

    async def _request_user_input(
        self, action: RustProvidedToolCallAction
    ) -> RustToolSucceededEvent | RustFailTurnEvent:
        future: asyncio.Future[tuple[bool, JsonValue]] = (
            asyncio.get_running_loop().create_future()
        )
        runtime = self._runtime
        pending_user_question = getattr(runtime, "pending_user_question", None)
        reopened = (
            pending_user_question(action) if pending_user_question is not None else None
        )
        callback = reopened or _user_input_callback(
            session_id=self._session_id,
            callback_id=_unique_callback_id("user-input", action.call_id),
            action=action,
            created_at=_now_milliseconds(),
            input_entry_id=_turn_input_entry_id(
                self._current_state_and_watermark()[0].latest_turn, action.turn_id
            ),
        )
        callback_id = _required_str(callback, "callbackId")
        self._user_input_waiters[callback_id] = future
        try:
            await self._open_callback_once_stored(
                runtime,
                callback_id,
                "user_input",
                callback,
                future,
                stored=reopened is not None,
            )
            accepted, value = await future
            if accepted:
                return RustToolSucceededEvent(
                    action_id=action.action_id,
                    call_id=action.call_id,
                    result=RustToolSuccessResult(
                        content=[RustTextContentBlock(text=json.dumps(value))],
                        structured_content=value,
                    ),
                )
            return RustFailTurnEvent(
                action_id=action.action_id,
                expected_turn_id=action.turn_id,
                error=RustProtocolError(
                    code="callback_delivery_failed",
                    message=_callback_failure_message(value),
                    retryable=False,
                ),
            )
        finally:
            self._user_input_waiters.pop(callback_id, None)
            if self._open_callbacks.pop(callback_id, None) is not None:
                self._publish_session_state_update()

    async def _record_settled_user_input(self, resolved_event: JsonObject) -> None:
        """Keep a settled question in durable history so a reopened session shows it.

        The record is for display only: a failed write must not keep the
        answer from the turn waiting on it.
        """
        callback = cast(JsonObject, resolved_event["callback"])
        runtime = self._runtime
        detail = cast(JsonObject, callback["detail"])
        if runtime is None or detail["kind"] != "user_input":
            return
        try:
            await runtime.append_public_history_entries([callback])
        except Exception:
            logger.warning(
                "Settled question not kept in history",
                extra={"session_id": self._session_id},
                exc_info=True,
            )

    async def _interrupt_active_turn_from_callback(
        self, callback: JsonObject | None
    ) -> None:
        async with self._lifecycle_lock:
            runtime = self._runtime
            if runtime is None:
                return
            expected_turn_id = _str_field(callback, "turnId") or self.active_turn_id
            if expected_turn_id is None:
                return
            await self._interrupt_core_turn(
                runtime, expected_turn_id, reason="approval cancel_turn"
            )

    async def _cancel_active_work(self, *, keep_open: bool = False) -> None:
        """Close open callbacks and stop the active Turn's task.

        ``keep_open`` leaves questions to the user and approvals pending in the
        store, as a stopping Session does: the Turn that resumes asks them
        again under the same callback.
        """
        # Approvals are asked one at a time, so the Turn's other calls may still
        # be waiting to ask: they must not open a prompt once this one is closed.
        # A stopping Session keeps them, like the approvals already open.
        if not keep_open:
            self._approvals_closed_turn_id = self.active_turn_id
        await self._close_open_callbacks("Turn interrupted", keep_open=keep_open)
        task = self._active_turn_task
        if (
            task is not None
            and not task.done()
            and self._task_has_terminal_projection(task)
        ):
            self._settling_turn_tasks.add(task)
            self._active_turn_task = None
            self._reserved_turn_id = None
            self._active_queue_item_id = None
            return
        self._active_turn_task = None
        self._reserved_turn_id = None
        self._active_queue_item_id = None
        if task is None or task.done():
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    def _task_has_terminal_projection(self, task: asyncio.Task[None]) -> bool:
        runtime = self._runtime
        turn_id = self._turn_task_ids.get(task)
        if runtime is None or turn_id is None:
            return False
        return runtime.turn_has_ended(turn_id)

    async def _close_open_callbacks(
        self, reason: str, *, keep_open: bool = False
    ) -> None:
        # Answering and closing share one claim until persistence and local state
        # agree. A concurrent interrupt must not journal a second callback result.
        async with self._callback_lock:
            settlement = asyncio.create_task(
                self._close_open_callbacks_locked(reason, keep_open=keep_open)
            )
            try:
                await asyncio.shield(settlement)
            except asyncio.CancelledError:
                await settlement
                raise

    async def _close_open_callbacks_locked(
        self, reason: str, *, keep_open: bool
    ) -> None:
        callbacks = {} if keep_open else dict(self._open_callbacks)
        for callback in callbacks.values():
            runtime = self._runtime
            resolve_callback = getattr(runtime, "resolve_callback_durable", None)
            if resolve_callback is not None:
                await resolve_callback(
                    _required_str(callback, "callbackId"),
                    {"code": "callback_closed", "message": reason},
                    failed=True,
                )
        for callback_id in callbacks:
            self._open_callbacks.pop(callback_id, None)
        self._closed_callback_ids.update(callbacks)
        for callback in callbacks.values():
            cancelled = _callback_cancelled_event(callback, reason)
            self._publish_event(cancelled)
            await self._record_settled_user_input(cancelled)
        if keep_open:
            # Their waiters are left to the cancelled Turn, which leaves its
            # Actions open rather than recording a denial.
            return
        for waiter in self._approval_waiters.values():
            if not waiter.done():
                waiter.set_result(ApprovalGrant.DENY)
        self._approval_waiters.clear()
        for waiter in self._user_input_waiters.values():
            if not waiter.done():
                waiter.set_result((False, {"message": reason}))
        self._user_input_waiters.clear()
        if callbacks:
            self._publish_session_state_update()

    def _close_callback_locally(self, callback_id: str, reason: str) -> None:
        callback = self._open_callbacks.pop(callback_id, None)
        self._closed_callback_ids.add(callback_id)
        if callback is not None:
            self._publish_event(_callback_cancelled_event(callback, reason))
        approval_waiter = self._approval_waiters.pop(callback_id, None)
        if approval_waiter is not None and not approval_waiter.done():
            approval_waiter.set_result(ApprovalGrant.DENY)
        user_input_waiter = self._user_input_waiters.pop(callback_id, None)
        if user_input_waiter is not None and not user_input_waiter.done():
            user_input_waiter.set_result((False, {"message": reason}))
        if callback is not None:
            self._publish_session_state_update()

    async def _settle_inactive_turn_tasks(self) -> None:
        """Finish terminal durability work and cancel other orphaned Turns.

        A terminal projection clears ``_active_turn_task`` before
        ``DurableSessionRuntime.command`` writes its receipt and compacts the
        store. Those tasks must finish before the Runtime closes. Other tasks
        lost active ownership without a matching terminal Turn and are cancelled.
        """
        tasks = [task for task in self._turn_tasks if not task.done()]
        for task in tasks:
            if task not in self._settling_turn_tasks:
                task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task

    async def _cancel_queue_drain_task(self) -> None:
        for task in (
            self._queue_drain_task,
            self._waiting_turn_steer_task,
            *self._idle_turn_start_tasks,
        ):
            if task is None or task.done():
                continue
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self._queue_drain_task = None
        self._waiting_turn_steer_task = None

    def _reject_integration_change(self) -> None:
        """Refuse an MCP or connector change that could split a turn.

        Before promotion no Core holds the routes: a reserved turn's Runtime is
        built from these snapshots, so changing them cannot split a turn.
        During promotion the Runtime is being built from them, so it can.
        """
        if self._promotion_conflict_id is not None:
            raise HarnessTurnConflictError(self._promotion_conflict_id)
        if self._runtime is not None:
            self._reject_active_turn()

    @property
    def _holds_left_turn(self) -> bool:
        return self._held_turn_id is not None

    def _hold_left_turn(
        self, turn_id: str, end_turn: Callable[[], Awaitable[bool]]
    ) -> None:
        """Leave the turn a stopped process left as it is, for its owner: no
        turn starts, steers or queues until it is released. An interrupt ends
        it through ``end_turn``, without running anything it left open.
        """
        self._held_turn_id = turn_id
        self._end_held_turn = end_turn

    def _carry_on_left_turn(self, recover: Awaitable[None]) -> Awaitable[None]:
        """Release the held turn and carry it on through ``recover``; a stop
        meanwhile waits for it, then ends the turn it started. No other turn
        starts or queues until it has.
        """
        turn_id = self._held_turn_id
        self._release_left_turn()
        carrying_on = asyncio.ensure_future(recover)
        self._carrying_on = carrying_on
        self._carrying_on_turn_id = turn_id
        self._carried_on_turn_id = turn_id

        async def carried_on() -> None:
            try:
                await carrying_on
            finally:
                if self._carrying_on is carrying_on:
                    self._carrying_on = None
                    self._carrying_on_turn_id = None

        return carried_on()

    def _carried_on_children_only(self, turn_ids: frozenset[str]) -> None:
        # A held carry-on names a child's turn; the root has none to end.
        self._carried_on_turn_id = None
        self._carried_on_child_turn_ids = turn_ids

    def _release_left_turn(self) -> None:
        self._held_turn_id = None
        self._end_held_turn = None

    async def _end_left_turn(
        self,
        reason: str,
        *,
        once_idle: Callable[[], Awaitable[None]] | None = None,
        expected_turn_id: str | None = None,
    ) -> None:
        """End the turn a stopped process left, as interrupted, running nothing.
        A held turn still refuses other turns until it has ended.
        """
        runtime = self._runtime
        if runtime is None:
            self._release_left_turn()
            return
        try:
            await runtime.end_left_turn(reason, expected_turn_id=expected_turn_id)
        finally:
            self._release_left_turn()
        self._advance_watermark(runtime)
        self._publish_session_state_update()
        if once_idle is not None:
            await once_idle()

    async def _end_recovered_turn(self, reason: str) -> bool:
        """End, as interrupted, the turn a resume carried on, if it still runs,
        or left open when carrying it on failed. False when that turn had
        already ended, so the turn and subagents running now are not the
        restart's.
        """
        carrying_on = self._carrying_on
        if carrying_on is not None:
            await asyncio.wait({carrying_on})
        task = self._recovered_turn_task
        runtime = self._runtime
        left = self._carried_on_turn_id
        if runtime is None or left is None:
            return False
        # Under the lock no turn starts, and the end names the turn it ends: a
        # later turn is not the restart's to end, even while its recovery
        # still settles.
        async with self._lifecycle_lock:
            if runtime.inspection.active_turn_id != left:
                return False
            if task is None or task.done():
                # A carry-on that failed, before or after its task started,
                # leaves its turn open in Core with nothing driving it.
                await self._end_left_turn(reason, expected_turn_id=left)
                return True
            await self._interrupt_core_turn(runtime, left, reason=reason)
        return True

    def _reject_held_turn(self) -> None:
        if self._held_turn_id is not None:
            raise HarnessTurnConflictError(self._held_turn_id)
        if self._carrying_on_turn_id is not None:
            raise HarnessTurnConflictError(self._carrying_on_turn_id)

    def _reject_active_turn(self) -> None:
        self._reject_held_turn()
        if self._promotion_conflict_id is not None:
            raise HarnessTurnConflictError(self._promotion_conflict_id)
        for task in tuple(self._turn_tasks):
            if task.done():
                self._clear_finished_turn_task(task)
        active_task = self._active_turn_task
        if active_task is not None and active_task.done():
            self._clear_finished_turn_task(active_task)
        # Local setup only, so deliberately not Core's turn: resuming a session
        # prepares connectors and MCP while Core still owns the turn it restores.
        active_turn_id = self._reserved_turn_id
        if active_turn_id is not None:
            raise HarnessTurnConflictError(active_turn_id)

    def _require_mcp_runtime(self) -> MCPRuntime:
        if self._mcp_runtime is None:
            raise HarnessNotImplementedError("MCP is not configured on this Runtime")
        return self._mcp_runtime

    def _require_connector_runtime(self) -> ConnectorRuntime:
        if self._connector_runtime is None:
            self._raise_not_implemented("connector runtime")
        return self._connector_runtime

    def _reconcile_active_turn_from_event(self, event: JsonObject) -> None:
        if event.get("type") == "session_state_updated":
            state = event.get("state")
            session = state.get("session") if isinstance(state, dict) else None
            status = session.get("status") if isinstance(session, dict) else None
            if isinstance(status, dict) and status.get("type") in {
                "idle",
                "failed",
                "archived",
            }:
                # A provider retry only exists while a completion is in flight, so
                # any terminal status retires it, even one that does not end a turn
                # this backend is tracking.
                self._retrying = None
                # A turn accepted but not yet handed to a task cannot be the one
                # this event ends, and a late event must not drop it.
                if self._active_turn_task is not None:
                    self._reserved_turn_id = None
                    self._active_queue_item_id = None
                    self._active_turn_task = None

    def _clear_finished_turn_task(self, task: asyncio.Task[None]) -> None:
        self._reap_finished_turn_task(task)
        # Every finished turn is a boundary, including one whose task the event
        # sink already unhooked -- reaping returns early for those, and
        # ``active_turn_id`` is clear either way by the time we are here.
        self._schedule_turn_settlement()
        # Input that may start a Turn and arrived while this one ended found
        # it still reserved; its Turn starts now.
        if not task.cancelled() and self._active_turn_task is None:
            self._schedule_idle_turn_if_owed()

    def _reap_finished_turn_task(self, task: asyncio.Task[None]) -> None:
        self._turn_tasks.discard(task)
        self._settling_turn_tasks.discard(task)
        turn_id = self._turn_task_ids.pop(task, None)
        cancelled = task.cancelled()
        if turn_id is not None:
            self._turn_terminal_events.setdefault(turn_id, asyncio.Event()).set()
        exception = None if cancelled else task.exception()
        if task is not self._active_turn_task:
            if exception is not None:
                self._publish_failed_turn(turn_id, exception, handle_queue=False)
            return
        queue_item_id = self._active_queue_item_id
        self._active_turn_task = None
        self._reserved_turn_id = None
        self._active_queue_item_id = None
        if exception is not None:
            self._publish_failed_turn(turn_id, exception, queue_item_id=queue_item_id)
        elif not cancelled:
            self._schedule_turn_queue_drain()
        self._notify_work_state_changed()

    def _schedule_turn_settlement(self) -> None:
        """Let the Host land parked configuration now the turn is really over.

        ``active_turn_id`` reports the reserved turn until this reaping runs, so
        a Host that settles on the turn's own last event still sees a turn in
        flight and holds its change back. Between turns is here. Nothing awaits
        this settle: a failure is logged, and the settle that opens the next
        turn raises it again where it matters.
        """
        settle = self._settle_configuration
        if settle is None:
            return
        task = asyncio.ensure_future(settle())
        task.add_done_callback(self._log_failed_turn_settlement)

    def _log_failed_turn_settlement(self, task: asyncio.Future[None]) -> None:
        if task.cancelled() or (error := task.exception()) is None:
            return
        logger.warning(
            "Turn-end settlement failed",
            extra={"harness_backend": "unified", "session_id": self._session_id},
            exc_info=error,
        )

    def _notify_work_state_changed(self) -> None:
        self._schedule_waiting_turn_steer()
        runtime = self._runtime
        if runtime is not None:
            background_processes = tuple(runtime.background_processes)
            if background_processes != self._background_processes_snapshot:
                self._background_processes_snapshot = background_processes
                self._state = self._state.model_copy(
                    update={"background_processes": list(background_processes)}
                )
                self._publish_session_state_update()
        callback = self._on_work_state_changed
        if callback is None:
            return
        result = callback(self._session_id)
        if isinstance(result, Awaitable):
            asyncio.ensure_future(result)

    def _publish_failed_turn(
        self,
        turn_id: str | None,
        exception: BaseException,
        *,
        queue_item_id: str | None = None,
        handle_queue: bool = True,
    ) -> None:
        logger.exception(
            "Unified turn command failed",
            extra={"harness_backend": "unified", "session_id": self._session_id},
            exc_info=exception,
        )
        if turn_id is None:
            return
        # The turn is over, so nothing is retrying. Cleared before the state is
        # read so the failure is the event that reports the retry gone.
        self._retrying = None
        now = _now_milliseconds()
        state = (
            getattr(self._runtime, "projection", self._state)
            if self._runtime is not None
            else self._state
        )
        message = str(exception) or type(exception).__name__
        published = self._published_failed_turn
        already_published = (
            isinstance(published, dict)
            and published.get("status") == "failed"
            and published.get("id") == turn_id
        )
        latest = state.latest_turn
        if isinstance(latest, FailedPublicTurn) and latest.id == turn_id:
            # Core already announced this failure while settling the drive.
            # A new completedAt is a second ending.
            failed_turn = latest
        elif self._runtime is not None and self._runtime.turn_has_ended(turn_id):
            # The command can fail writing the projection after Core ended the
            # Turn. Recovery publishes that outcome; a synthetic failure here
            # would permanently give subscribers a different terminal event.
            return
        elif already_published and isinstance(published, dict):
            failed_turn = FailedPublicTurn.model_validate(published)
        else:
            failed_turn = FailedPublicTurn(
                id=turn_id,
                session_id=self._session_id,
                queue_item_id=queue_item_id or _turn_queue_item_id(latest, turn_id),
                input_entry_id=_turn_input_entry_id(latest, turn_id),
                started_at=getattr(latest, "started_at", now),
                completed_at=now,
                error=PublicError(code=type(exception).__name__, message=message),
            )
        failed = state.model_copy(
            update={
                "session": state.session.model_copy(
                    update={
                        "status": FailedSessionStatus(message=message),
                        "updated_at": now,
                    }
                ),
                "latest_turn": failed_turn,
            }
        )
        self._state = failed
        self._local_terminal_state_watermark = self._current_projection_watermark()
        if not already_published:
            self._published_failed_turn = cast(
                JsonObject, failed_turn.model_dump(mode="json", by_alias=True)
            )
        event = state_updated_event(failed, session_id=self._session_id)
        if handle_queue:
            self._publish_event(event, settles_turn_task=False)
        else:
            self._publish_sequenced_event(event)

    def _publish_reserved_turn_interrupted(
        self, turn_id: str, *, started_at: int, reason: str
    ) -> None:
        # See _publish_failed_turn: an interrupt ends the turn, so the retry it
        # was waiting on is retired before the terminal state is composed.
        self._retrying = None
        now = _now_milliseconds()
        state, _watermark = self._current_state_and_watermark()
        history_entries = map_entries(
            state.history.entries,
            lambda entry: (
                {
                    **entry,
                    "updatedAt": now,
                    "generationStatus": "completed",
                    "state": {
                        "status": "cancelled",
                        "reason": reason,
                        "outputText": "",
                        "display": {"success": False, "message": "Cancelled"},
                    },
                }
                if entry.get("type") == "effect"
                and entry.get("turnId") == turn_id
                and entry.get("generationStatus") != "completed"
                else entry
            ),
            Scope(turn_id=turn_id, unsettled=True),
        )
        interrupted = state.model_copy(
            update={
                "session": state.session.model_copy(
                    update={"status": IdleSessionStatus(), "updated_at": now}
                ),
                "latest_turn": InterruptedPublicTurn(
                    id=turn_id,
                    session_id=self._session_id,
                    input_entry_id=_turn_input_entry_id(state.latest_turn, turn_id),
                    started_at=started_at,
                    completed_at=now,
                    reason=reason,
                ),
                "history": state.history.model_copy(
                    update={"entries": history_entries}
                ),
            }
        )
        self._state = interrupted
        self._local_terminal_state_watermark = self._current_projection_watermark()
        self._publish_event(
            state_updated_event(interrupted, session_id=self._session_id)
        )

    def _snapshot(self, history_limit: int) -> SessionSnapshot:
        hold = self._compaction
        state, watermark = (
            (hold.visible_state, hold.watermark)
            if hold is not None and not hold.detached
            else self._published_state()
        )
        history = state.history
        page = LatestPublicHistoryPage(cursor=history.cursor)
        if history_limit:
            # A page holding the whole history keeps a lazily loaded one as it
            # is, older chunks still on disk.
            entries = (
                history_copy(history.entries)
                if history_limit >= len(history.entries)
                else history_window(history.entries, history_limit)
            )
            page = page.model_copy(update={"entries": entries})
        return SessionSnapshot(
            state=state.model_copy(update={"history": page}),
            history_limit=history_limit,
            watermark=watermark,
        )

    def _current_state_and_watermark(self) -> tuple[PublicSessionState, int]:
        state = self._state
        if self._local_terminal_state_watermark is not None:
            if self._runtime is not None and hasattr(self._runtime, "projection"):
                runtime_state = self._runtime.projection
                local_turn = self._state.latest_turn
                local_turn_id = (
                    local_turn.id
                    if isinstance(local_turn, FailedPublicTurn | InterruptedPublicTurn)
                    else None
                )
                runtime_status = runtime_state.session.status
                runtime_latest_turn = runtime_state.latest_turn
                runtime_still_runs_local_turn = local_turn_id is not None and (
                    (
                        isinstance(runtime_status, RunningSessionStatus)
                        and runtime_status.active_turn_id == local_turn_id
                    )
                    or (
                        getattr(runtime_latest_turn, "status", None) == "in_progress"
                        and getattr(runtime_latest_turn, "id", None) == local_turn_id
                    )
                )
                if (
                    self._runtime.watermark > self._local_terminal_state_watermark
                    and not runtime_still_runs_local_turn
                ):
                    state = runtime_state
        elif self._runtime is not None and hasattr(self._runtime, "projection"):
            state = self._runtime.projection
        state = self._with_background_processes(state)
        if state.retrying == self._retrying:
            # Every read and every published event lands here, and nothing is
            # retrying almost always, so the common case must not pay for a copy
            # of a state that grows with the session.
            return state, self._current_event_id()
        return state.model_copy(
            update={"retrying": self._retrying}
        ), self._current_event_id()

    def _with_background_processes(
        self, state: PublicSessionState
    ) -> PublicSessionState:
        if not self._background_processes_snapshot and not state.background_processes:
            return state
        if tuple(state.background_processes) == self._background_processes_snapshot:
            return state
        return state.model_copy(
            update={"background_processes": list(self._background_processes_snapshot)}
        )

    async def _set_provider_retry(
        self, *, turn_id: str, call_id: str, retry: ProviderRetry | None
    ) -> None:
        # The live turn is a property over Core's inspection and the scheduled
        # task, not a field. Reading a private one raised AttributeError, which
        # the completion's retry observer swallowed, so nothing ever retried.
        if retry is not None and turn_id != self.active_turn_id:
            return
        if retry is None:
            # A clear ends only its own call's retry. Matching on the call ID
            # alone is enough because Core's action IDs are unique within the
            # Session.
            if self._retrying is None:
                return
            if self._retrying.call_id != call_id:
                logger.debug(
                    "Ignoring the retry clear of call %s: call %s is retrying",
                    call_id,
                    self._retrying.call_id,
                )
                return
            updated = None
        else:
            updated = PublicRetryState(
                turn_id=turn_id,
                call_id=call_id,
                category=retry.category,
                detail=retry.detail,
                retry_at=_now_milliseconds() + round(retry.delay_s * 1000),
                retry_attempt=retry.retry_attempt,
            )
        if updated == self._retrying:
            return
        self._retrying = updated
        self._publish_session_state_update()

    def _with_open_callbacks(self, state: PublicSessionState) -> PublicSessionState:
        return state.model_copy(
            update={
                "active_callbacks": list(self._open_callbacks.values()),
                "session": self._session_with_open_callbacks(state.session),
            }
        )

    def _session_with_open_callbacks(self, session: PublicSession) -> PublicSession:
        blocked = self._blocked_status()
        if blocked is not None and _held_by_open_callback(session.status.type):
            return session.model_copy(update={"status": blocked})
        return session

    def _blocked_status(self) -> BlockedSessionStatus | None:
        """The status of a session whose latest open callback holds its turn."""
        callbacks = list(self._open_callbacks.values())
        if not callbacks:
            return None
        callback = callbacks[-1]
        active_turn_id = _str_field(callback, "turnId") or self.active_turn_id
        if active_turn_id is None:
            return None
        detail = _field(callback, "detail", default={})
        callback_kind = (
            detail.get("kind") if isinstance(detail, dict) else None
        ) or "approval"
        return BlockedSessionStatus(
            active_turn_id=active_turn_id,
            callback_id=_required_str(callback, "callbackId"),
            callback_kind=callback_kind,
        )

    async def holds_images(self) -> bool:
        """Whether committed history or queued input holds an image a model would read as one.

        A Session with no Runtime has no history yet.
        """
        if self._turn_queue.holds_block(is_image_block):
            return True
        runtime = self._runtime
        return runtime is not None and await runtime.history_holds_images()

    async def check_config_fits(self, config: SessionConfig) -> None:
        """Refuse a configuration whose model this Session's context cannot fit.

        Raises HarnessConfigurationRejectedError with Core's reason and
        applies nothing, so a Host can refuse a model pick before persisting
        it. A Session with no Runtime has no context yet, so anything fits.
        """
        runtime = self._runtime
        if runtime is not None:
            await runtime.check_settings_fit(config.core.settings)

    def publish_notice(
        self, message: str, *, level: str = "warning", code: str | None = None
    ) -> None:
        """Emit an out-of-band remark that changes nothing about the session.

        A plugin reload that found a source still unreachable has something to
        say and nothing to report: the command succeeded, the session did not
        change, and there is no procedure result to carry the remark. It rides
        the same queue the MCP and connector runtimes already publish signals
        on, so a subscriber sees it in order with everything else. ``code``
        names the remark for a client that handles it on its own.
        """
        event: JsonObject = {"type": "notice", "level": level, "message": message}
        if code is not None:
            event["code"] = code
        self._publish_event(event)

    def _publish_session_state_update(self) -> None:
        state, _watermark = self._published_state()
        self._publish_sequenced_event(
            state_updated_event(state, session_id=self._session_id)
        )

    def _published_state(self) -> tuple[PublicSessionState, int]:
        """The current state with every part this backend owns, and its watermark."""
        state, watermark = self._current_state_and_watermark()
        return self._with_open_callbacks(state).model_copy(
            update={"turn_queue": self.turn_queue}
        ), watermark

    def _with_harness_owned_state(self, event: JsonObject) -> JsonObject:
        """Stamp the state this backend owns onto a published state event.

        The turn queue, background processes, open callbacks, and
        provider-retry indicator are the Harness's, not the projection's, so an
        event minted by the projector carries none of them. Emitting one without
        them reads downstream as empty state and silently retires work that is
        still in flight.
        """
        if event.get("type") != "session_state_updated":
            return event
        raw_state = event.get("state")
        if not isinstance(raw_state, dict):
            return event
        state = {
            **raw_state,
            "activeCallbacks": list(self._open_callbacks.values()),
            "backgroundProcesses": [
                process.model_dump(mode="json", by_alias=True)
                for process in self._background_processes_snapshot
            ],
            "turnQueue": self.turn_queue.model_dump(mode="json", by_alias=True),
        }
        if "latestTurn" in raw_state:
            state["latestTurn"] = self._published_latest_turn(raw_state["latestTurn"])
        session = raw_state.get("session")
        blocked = self._blocked_status()
        if (
            blocked is not None
            and isinstance(session, dict)
            and _held_by_open_callback(_str_field(session.get("status"), "type"))
        ):
            state["session"] = {
                **session,
                "status": blocked.model_dump(mode="json", by_alias=True),
            }
        # Absent means "not retrying": the field is omitted when unset so a
        # reader that predates it keeps parsing.
        if self._retrying is None:
            state.pop("retrying", None)
        else:
            state["retrying"] = self._retrying.model_dump(mode="json", by_alias=True)
        return {**event, "state": state}

    def _published_latest_turn(self, turn: object) -> object:
        """The latest turn as already published, when it is the same failure."""
        if not isinstance(turn, dict) or turn.get("status") != "failed":
            return turn
        turn_id = turn.get("id")
        if not isinstance(turn_id, str):
            return turn
        published = self._published_failed_turn
        if published is not None and published.get("id") == turn_id:
            return published
        # Whichever side shows this failure first defines the object clients
        # keep. The other side reuses it, so a later completedAt cannot end
        # the turn a second time.
        remembered = cast(JsonObject, dict(turn))
        self._published_failed_turn = remembered
        return remembered

    def _with_next_event_id(self, event: JsonObject) -> JsonObject:
        event_id = self._next_event_id(event.get("eventId"))
        return {**event, "eventId": event_id}

    def _next_event_id(self, candidate: object = None) -> int:
        if isinstance(candidate, int) and candidate > self._event_id:
            self._event_id = candidate
        else:
            self._event_id = self._current_event_id() + 1
        return self._event_id

    def _current_event_id(self) -> int:
        runtime_watermark = self._current_projection_watermark()
        return max(self._event_id, self._watermark, runtime_watermark)

    def _current_projection_watermark(self) -> int:
        return self._runtime.watermark if self._runtime is not None else self._watermark

    @staticmethod
    def _raise_not_implemented(method: str) -> Never:
        raise HarnessNotImplementedError(f"The {method} method is not implemented yet.")


@dataclass(frozen=True, slots=True)
class _SessionBackendResult:
    response: object
    after_response: Callable[[], None] | None = None
    on_response_abandoned: Callable[[], None] | None = None
    buffered_events: tuple[JsonObject, ...] = ()


@dataclass(frozen=True, slots=True)
class _PublicTurn:
    id: str
    session_id: str
    status: str
    started_at: int


@dataclass(frozen=True, slots=True)
class _TurnStartResponse:
    turn: _PublicTurn
    last_event_id: int


@dataclass(frozen=True, slots=True)
class _TurnStartPayload:
    turn_id: str
    content: list[RustContentBlock]
    client_command_id: str
    params: dict[str, JsonValue]
    abandon_on_restart: bool
    # Model-only context, with no user message, starts the Turn.
    as_context: bool = False


def turn_start_response(_transition: object) -> JsonValue:
    """The receipt a turn start is answered with, live or after a restart."""
    return {}


def _deferred_turn_start_payload(
    request: TurnStartRequest, *, image_source_roots: tuple[Path, ...]
) -> _TurnStartPayload:
    content = _rust_session_content_blocks(
        list(request.message), image_source_roots=image_source_roots
    )
    if request.client_user_message_id is not None:
        content = _with_content_meta(
            content, {"vibe_client_message_id": request.client_user_message_id}
        )
    if request.user_display_content is not None:
        content = _with_content_meta(
            content,
            {
                "vibe.userDisplayContent": request.user_display_content.model_dump(
                    mode="json", by_alias=True
                )
            },
        )
    if request.injected:
        # Host-injected turns stay model-visible but must not surface as
        # public user history, so the projection can recognize them.
        content = _with_content_meta(content, {INJECTED_META_KEY: True})
    if request.content_meta:
        content = _with_content_meta(content, request.content_meta)
    if not content:
        raise ValueError("Unified Harness turn/start currently requires user content")
    turn_id = f"turn-{secrets.token_hex(16)}"
    return _TurnStartPayload(
        turn_id=turn_id,
        content=content,
        client_command_id=request.idempotency_key or turn_id,
        params=cast(
            dict[str, JsonValue],
            request.model_dump(mode="json", by_alias=True, exclude_none=True),
        ),
        abandon_on_restart=not request.idempotency_key,
    )


def _turn_start_payload(
    params: object, *, image_source_roots: tuple[Path, ...]
) -> _TurnStartPayload:
    raw = cast(Any, params)
    _required_str(raw, "session_id")
    content = (
        _context_input(raw, image_source_roots=image_source_roots)
        if getattr(raw, "as_context", False)
        else _rust_content_blocks(
            raw.message,
            getattr(raw, "client_user_message_id", None),
            image_source_roots=image_source_roots,
        )
    )
    user_display_content = getattr(raw, "user_display_content", None)
    if user_display_content is not None:
        content = _with_content_meta(
            content,
            {
                "vibe.userDisplayContent": user_display_content.model_dump(
                    mode="json", by_alias=True
                )
            },
        )
    if getattr(raw, "injected", False):
        content = _with_content_meta(content, {INJECTED_META_KEY: True})
    if not content:
        raise ValueError(
            "Unified Harness turn/start currently supports text input only"
        )
    turn_id = f"turn-{secrets.token_hex(16)}"
    dumped = raw.model_dump(mode="json", by_alias=True, exclude_none=True)
    idempotency_key = getattr(raw, "idempotency_key", None)
    return _TurnStartPayload(
        turn_id=turn_id,
        content=content,
        client_command_id=idempotency_key or turn_id,
        params=cast(dict[str, JsonValue], dumped),
        abandon_on_restart=not idempotency_key,
        as_context=bool(getattr(raw, "as_context", False)),
    )


@dataclass(frozen=True, slots=True)
class _TurnContext:
    """Context messages Core gets before a user message, one command each."""

    entries: tuple[PreparedTurnEntry, ...]
    # The params each entry's command saves: the transport's blocks as sent, so
    # a file stays a path, as in the message's params, not the bytes Core reads.
    saved_params: tuple[dict[str, JsonValue], ...]
    command_id: str
    session_id: str
    abandon_on_restart: bool

    async def add_to(self, runtime: DurableSessionRuntime) -> None:
        for index, (entry, params) in enumerate(
            zip(self.entries, self.saved_params, strict=True)
        ):
            command_id = f"{self.command_id}:context:{index}"
            await runtime.command_without_driving_actions(
                client_command_id=command_id,
                method="turn/context",
                params=params,
                command=RustContextMessageEvent(
                    content=_with_input_id(
                        list(entry.content), self.session_id, command_id
                    )
                ),
                response_factory=lambda _transition: {},
                abandon_on_restart=self.abandon_on_restart,
            )


def _sent_context(
    params: object,
    *,
    command_id: str,
    abandon_on_restart: bool,
    image_source_roots: tuple[Path, ...],
) -> _TurnContext:
    """The context messages sent with ``params``, in the order the model reads them.

    Each keeps its blocks as sent, marked so the model reads it in a `<Context>`
    block (see ``show_context``). A message that names its entry names its context commands after it, each
    with params that hold only its own context message. When a steer finds its
    Turn ended after its context reached Core, the start that sends the message instead replays
    those commands rather than adding the context twice.
    """
    contexts = getattr(params, "context", ())
    session_id = _required_str(params, "session_id")
    entries = tuple(
        PreparedTurnEntry(
            role="context",
            content=tuple(
                _session_api_context(context, image_source_roots=image_source_roots)
            ),
        )
        for context in contexts
    )
    entry_id = getattr(params, "client_user_message_id", None)
    return _TurnContext(
        entries=entries,
        saved_params=tuple(
            {
                "sessionId": session_id,
                "content": [
                    cast(JsonValue, asdict(cast(Any, block))) for block in context
                ],
            }
            for context in contexts
        ),
        command_id=f"context-of-{entry_id}" if entry_id else command_id,
        session_id=session_id,
        abandon_on_restart=abandon_on_restart,
    )


def _context_input(
    params: object, *, image_source_roots: tuple[Path, ...]
) -> list[RustContentBlock]:
    """The content of an input that is context alone.

    Context a Session API client sent comes in ``params.context``, one list of
    blocks per context message, each marked (see ``_session_api_context``).
    Other context (the Host's own, such as a process wake) is ``params.message``.
    """
    contexts = getattr(params, "context", None)
    if not contexts:
        return _rust_content_blocks(
            cast(Any, params).message, None, image_source_roots=image_source_roots
        )
    return [
        block
        for context in contexts
        for block in _session_api_context(
            context, image_source_roots=image_source_roots
        )
    ]


def _session_api_context(
    blocks: object, *, image_source_roots: tuple[Path, ...]
) -> list[RustContentBlock]:
    """One context message a Session API client sent, as Core stores it: its blocks as
    sent, the first marked so the model reads them in a `<Context>` block (see
    ``show_context``).
    """
    return _with_content_meta(
        _rust_content_blocks(blocks, None, image_source_roots=image_source_roots),
        {SESSION_API_CONTEXT_META_KEY: True},
    )


def _prepare_turn_entries(
    entries: list[TurnInputEntry], *, image_source_roots: tuple[Path, ...]
) -> tuple[PreparedTurnEntry, ...]:
    prepared: list[PreparedTurnEntry] = []
    for entry in entries:
        content = _rust_session_content_blocks(
            entry.content, image_source_roots=image_source_roots
        )
        user_display_content = entry.annotations.vibe_user_display_content
        if user_display_content is not None:
            content = _with_content_meta(
                content,
                {
                    "vibe.userDisplayContent": user_display_content.model_dump(
                        mode="json", by_alias=True
                    )
                },
            )
        if entry.entry_id is not None:
            content = _with_content_meta(
                content, {"vibe_client_message_id": entry.entry_id}
            )
        prepared.append(PreparedTurnEntry(role=entry.role, content=tuple(content)))
    return tuple(prepared)


def _queued_steer_content(record: QueuedTurnRecord) -> list[RustContentBlock]:
    if any(entry.role == "context" for entry in record.prepared_entries):
        raise ValueError(
            "Unified Harness queued steering does not support context entries"
        )
    user_entry = next(
        (entry for entry in record.prepared_entries if entry.role == "user"), None
    )
    if user_entry is None or not user_entry.content:
        raise ValueError("Unified Harness queued steering requires user content")
    return list(user_entry.content)


def _text_block(text: str, meta: JsonObject | None) -> RustTextContentBlock:
    return RustTextContentBlock.model_validate({
        "type": "text",
        "text": text,
        **({"_meta": meta} if meta is not None else {}),
    })


def _with_loop_instructions_marked(
    blocks: list[RustContentBlock],
) -> list[RustContentBlock]:
    """The input with Vibe's `/loop` instructions marked, in the shape the app
    server sends them: a later text block that is a whole `<loop_instructions>`
    element, after a first text block that is a `/loop` command. A user's own
    block of that text, in any other message, stays the user's.
    """
    texts = [
        index
        for index, block in enumerate(blocks)
        if isinstance(block, RustTextContentBlock)
    ]
    if not texts or not is_loop_command(
        cast(RustTextContentBlock, blocks[texts[0]]).text
    ):
        return blocks
    marked = list(blocks)
    for index in texts[1:]:
        block = cast(RustTextContentBlock, marked[index])
        if is_loop_instructions(block.text):
            meta = {
                **(block.meta or {}),
                LOOP_INSTRUCTIONS_META_KEY: True,
                OMIT_FROM_CUT_META_KEY: True,
            }
            marked[index] = block.model_copy(update={"meta": meta})
    return marked


def _rust_session_content_blocks(
    content: list[SessionContentBlock], *, image_source_roots: tuple[Path, ...]
) -> list[RustContentBlock]:
    blocks: list[RustContentBlock] = []
    for block in content:
        if isinstance(block, SessionTextContentBlock):
            blocks.append(_text_block(block.text, None))
            continue
        if isinstance(block, SessionImageContentBlock):
            blocks.append(
                _session_image_content_block(
                    block, image_source_roots=image_source_roots
                )
            )
            continue
        if isinstance(block, SessionResourceLinkContentBlock):
            blocks.append(
                RustResourceLinkContentBlock(
                    uri=block.uri,
                    name=block.name or block.uri,
                    title=block.title,
                    description=block.description,
                    mime_type=block.media_type,
                    size=block.size,
                )
            )
            continue
        if isinstance(block, SessionEmbeddedResourceContentBlock):
            resource: RustTextResourceContents | RustBlobResourceContents
            if block.text is not None:
                resource = RustTextResourceContents(
                    uri=block.uri, mime_type=block.media_type, text=block.text
                )
            else:
                if block.blob is None:
                    raise RuntimeError("validated embedded resource has no content")
                resource = RustBlobResourceContents(
                    uri=block.uri, mime_type=block.media_type, blob=block.blob
                )
            blocks.append(RustEmbeddedResourceContentBlock(resource=resource))
            continue
        raise TypeError(f"Unsupported queued Turn content block: {block!r}")
    return _with_loop_instructions_marked(blocks)


def _session_image_content_block(
    block: SessionImageContentBlock, *, image_source_roots: tuple[Path, ...]
) -> RustImageContentBlock | RustEmbeddedResourceContentBlock:
    if block.uri.startswith("data:"):
        header, separator, data = block.uri.partition(",")
        if not separator or not header.endswith(";base64"):
            raise ValueError("Unified Harness image URI is not base64 data")
        media_type = block.media_type or header[5:-7]
        if not media_type:
            raise ValueError("Unified Harness image URI has no media type")
        return RustImageContentBlock(
            data=_validated_inline_image_data(data), mime_type=media_type
        )

    parsed = urlparse(block.uri)
    if parsed.scheme not in {"", "file"}:
        raise ValueError(
            f"Unified Harness queued image URI is not local: {block.uri!r}"
        )
    path = (
        Path(file_uri_to_path(block.uri))
        if parsed.scheme == "file"
        else Path(block.uri)
    )
    media_type = block.media_type
    if media_type is None:
        raise ValueError("Unified Harness queued image has no media type")
    encoded = _read_image_file_source(path, image_source_roots=image_source_roots)
    uri = block.uri if parsed.scheme == "file" else path.expanduser().resolve().as_uri()
    return file_image_content_block(data=encoded.data, uri=uri, mime_type=media_type)


def _with_content_meta(
    content: list[RustContentBlock], additions: JsonObject
) -> list[RustContentBlock]:
    if not content:
        return content
    updated = list(content)
    first = updated[0]
    meta = dict(first.meta or {})
    meta.update(additions)
    updated[0] = first.model_copy(update={"meta": meta})
    return updated


def _with_input_id(
    content: list[RustContentBlock], session_id: str, client_command_id: str
) -> list[RustContentBlock]:
    """``content`` with the id Core keeps it by, made from the command's id."""
    if not content or INPUT_ID_META_KEY in (content[0].meta or {}):
        return content
    return _with_content_meta(
        content, {INPUT_ID_META_KEY: f"{session_id}/{client_command_id}"}
    )


def _has_user_display_content(content: list[RustContentBlock]) -> bool:
    return any(
        isinstance(meta := getattr(block, "meta", None), dict)
        and "vibe.userDisplayContent" in meta
        for block in content
    )


def _scheduled_loop_notice(session_id: str, turn_id: str, loop_id: str) -> JsonObject:
    observed_at = _now_milliseconds()
    return {
        "type": "notice",
        "id": f"scheduled-loop-{turn_id}",
        "sessionId": session_id,
        "turnId": turn_id,
        "createdAt": observed_at,
        "updatedAt": observed_at,
        "generationStatus": "completed",
        "level": "info",
        "relatedEntryId": None,
        "inputEntryId": None,
        "message": f"Loop `{loop_id}` fired",
        "details": {"kind": "scheduled_loop_fired", "loopId": loop_id},
    }


def _rust_content_blocks(
    message: object,
    client_message_id: str | None,
    *,
    image_source_roots: tuple[Path, ...],
) -> list[RustContentBlock]:
    blocks: list[RustContentBlock] = []
    for block in cast(Any, message):
        block_type = getattr(block, "type", None)
        match block_type:
            case "text":
                blocks.append(_text_block(block.text, None))
            case "image":
                attachment = block.attachment
                source = attachment.source
                source_kind = getattr(source, "kind", None)
                match source_kind:
                    case "inline":
                        image = RustImageContentBlock(
                            data=_validated_inline_image_data(source.data),
                            mime_type=attachment.mime_type,
                        )
                    case "file":
                        path = Path(source.path)
                        encoded = _read_image_file_source(
                            path, image_source_roots=image_source_roots
                        )
                        image = file_image_content_block(
                            data=encoded.data,
                            uri=path.expanduser().resolve().as_uri(),
                            mime_type=attachment.mime_type,
                        )
                    case _:
                        raise ValueError(
                            "Unified Harness message input does not support "
                            f"image source kind: {source_kind!r}"
                        )
                blocks.append(image)
            case "resource":
                resource = block.resource
                resource_kind = getattr(resource, "kind", None)
                match resource_kind:
                    case "link":
                        blocks.append(
                            RustResourceLinkContentBlock(
                                uri=resource.uri,
                                name=resource.name or resource.uri,
                                title=resource.title,
                                description=resource.description,
                                mime_type=resource.media_type,
                                size=resource.size,
                            )
                        )
                    case "text":
                        blocks.append(
                            RustEmbeddedResourceContentBlock(
                                resource=RustTextResourceContents(
                                    uri=resource.uri,
                                    mime_type=resource.media_type,
                                    text=resource.text,
                                )
                            )
                        )
                    case "blob":
                        blocks.append(
                            RustEmbeddedResourceContentBlock(
                                resource=RustBlobResourceContents(
                                    uri=resource.uri,
                                    mime_type=resource.media_type,
                                    blob=resource.blob,
                                )
                            )
                        )
                    case _:
                        raise ValueError(
                            "Unified Harness message input does not support "
                            f"resource kind: {resource_kind!r}"
                        )
            case _:
                raise ValueError(
                    "Unified Harness message input does not support "
                    f"content block type: {block_type!r}"
                )
    blocks = _with_loop_instructions_marked(blocks)
    if client_message_id:
        blocks = _with_content_meta(
            blocks, {"vibe_client_message_id": client_message_id}
        )
    return blocks


def _validated_inline_image_data(data: str) -> str:
    try:
        raw = base64.b64decode(data, validate=True)
    except ValueError as exc:
        raise ValueError("Unified Harness image data is not valid base64") from exc
    _check_image_bytes(raw)
    return data


def widened_workspace(
    workspace: SessionWorkspace, roots: tuple[Path, ...]
) -> SessionWorkspace:
    return SessionWorkspace(
        cwd=workspace.cwd,
        roots=tuple(dict.fromkeys((*workspace.roots, *roots))),
        path_space=workspace.path_space,
    )


def _read_image_file_source(
    path: Path, *, image_source_roots: tuple[Path, ...]
) -> _EncodedImageFile:
    source = path.expanduser().resolve()
    if not any(source.is_relative_to(root) for root in image_source_roots):
        raise ValueError(
            f"Image file is outside the workspace or session attachments: {source}"
        )
    try:
        size = source.stat().st_size
    except OSError as exc:
        raise ValueError(f"Failed to read image file {source}: {exc}") from exc
    _check_image_size(size)
    try:
        raw = source.read_bytes()
    except OSError as exc:
        raise ValueError(f"Failed to read image file {source}: {exc}") from exc
    _check_image_bytes(raw)
    return _EncodedImageFile(data=base64.b64encode(raw).decode("ascii"), size=len(raw))


def _check_image_size(size: int) -> None:
    if size > _MAX_IMAGE_BYTES:
        raise ValueError(_sandbox_helper.image_too_large_message(size))


def _check_image_bytes(raw: bytes) -> None:
    _check_image_size(len(raw))
    if _sandbox_helper.is_animated_gif(raw):
        raise ValueError(_sandbox_helper.ANIMATED_GIF_MESSAGE)
    if _sandbox_helper.is_truncated_png(raw):
        raise ValueError(_sandbox_helper.TRUNCATED_PNG_MESSAGE)


def _unique_callback_id(kind: str, call_id: str) -> str:
    """A callback ID no other request can share.

    Callbacks are named after the model's tool call ID, which a provider can
    reuse in a later turn, and both the stored callbacks and the public history
    keep the IDs of settled ones. The prefix stays ``{kind}-{call_id}-`` so a
    callback can still be matched to its call.
    """
    return f"{kind}-{call_id}-{secrets.token_hex(4)}"


_APPROVAL_CHOICES = (
    "approve",
    "approve_for_session",
    "approve_permanently",
    "deny",
    "cancel_turn",
)
_REMEMBERED_CHOICES = frozenset({"approve_for_session", "approve_permanently"})


def _approval_callback(
    *,
    session_id: str,
    callback_id: str,
    action: RustRuntimeBuiltinToolCallAction | RustProvidedToolCallAction,
    created_at: int,
    input_entry_id: str | None,
    related_entry_id: str,
    reason: str | None = None,
    required_permissions: tuple[JsonObject, ...] = (),
    can_remember: bool = True,
    gate: ApprovalGate = "ask",
) -> JsonObject:
    tool_name = gated_tool_name(action)
    message = tool_name
    status_text = f"Waiting for approval to run {tool_name}"
    if tool_name == "process.start":
        message = (
            "Start an interactive process. Vibe may send it further input until it exits "
            "or is stopped."
        )
        status_text = "Waiting for approval to start an interactive process"
    return cast(
        JsonObject,
        {
            "type": "callback",
            "id": callback_id,
            "sessionId": session_id,
            "turnId": action.turn_id,
            "createdAt": created_at,
            "updatedAt": created_at,
            "generationStatus": "in_progress",
            "relatedEntryId": related_entry_id,
            "inputEntryId": input_entry_id,
            "callbackId": callback_id,
            "title": f"Approve {tool_name}",
            "detail": {
                "kind": "approval",
                "effect": {
                    "kind": "tool",
                    "toolName": tool_name,
                    "input": action.call.arguments,
                    "display": {
                        "summary": tool_name,
                        "content": None,
                        "suffix": "",
                        "verb": "Run",
                        "message": message,
                        "settledVerb": "Ran",
                        "settledMessage": tool_name,
                        "statusText": status_text,
                    },
                },
                "requiredPermissions": list(required_permissions),
                "choices": [
                    choice
                    for choice in _APPROVAL_CHOICES
                    if (can_remember or choice not in _REMEMBERED_CHOICES)
                    # The app server remembers a guard's answer as the exact
                    # call, for this session only.
                    and not (gate == "guard" and choice == "approve_permanently")
                ],
                "relatedEntryId": related_entry_id,
                "reason": reason,
                "gate": gate,
            },
            "state": {"status": "open"},
        },
    )


def _user_input_callback(
    *,
    session_id: str,
    callback_id: str,
    action: RustProvidedToolCallAction,
    created_at: int,
    input_entry_id: str | None,
) -> JsonObject:
    return cast(
        JsonObject,
        {
            "type": "callback",
            "id": callback_id,
            "sessionId": session_id,
            "turnId": action.turn_id,
            "createdAt": created_at,
            "updatedAt": created_at,
            "generationStatus": "in_progress",
            "relatedEntryId": action.call_id,
            "inputEntryId": input_entry_id,
            "callbackId": callback_id,
            "title": "User input required",
            "detail": {
                "kind": "user_input",
                "request": action.call.arguments,
                "relatedEntryId": action.call_id,
            },
            "state": {"status": "open"},
        },
    )


def _callback_failure_message(value: JsonValue) -> str:
    if isinstance(value, dict):
        message = value.get("message")
        if isinstance(message, str) and message:
            return message
    return "Callback delivery failed"


def _callback_resolved_event(callback: JsonObject, result: object) -> JsonObject:
    error = _field(result, "error", default=None)
    if error is not None:
        return _callback_cancelled_event(callback, _required_error_message(error))
    output = _field(result, "output")
    resolved = dict(callback)
    resolved["updatedAt"] = _now_milliseconds()
    resolved["generationStatus"] = "completed"
    resolved["state"] = {"status": "answered", "output": _json_value(output)}
    return cast(JsonObject, {"type": "callback_resolved", "callback": resolved})


def _callback_cancelled_event(callback: JsonObject, reason: str) -> JsonObject:
    resolved = dict(callback)
    resolved["updatedAt"] = _now_milliseconds()
    resolved["generationStatus"] = "completed"
    resolved["state"] = {"status": "cancelled", "reason": reason}
    return cast(JsonObject, {"type": "callback_resolved", "callback": resolved})


def _required_error_message(error: object) -> str:
    message = _field(error, "message", default=None)
    return message if isinstance(message, str) and message else "Callback closed"


def _approval_answer(
    decision_type: str | None, deny_reason: str | None
) -> ApprovalAnswer:
    """Map an app-server decision type onto an approval answer (unknown -> deny).

    A deny that says why carries its reason to the denied call.
    """
    try:
        grant = ApprovalGrant(decision_type)
    except ValueError:
        grant = ApprovalGrant.DENY
    if grant is ApprovalGrant.DENY and deny_reason is not None:
        return ApprovalDenial(deny_reason)
    return grant


def _approval_deny_reason(result: object) -> str | None:
    """The reason of a valid Session API deny, ``{"decision": "deny", "reason": ...}``.

    None for any other answer, and for an answer ``DenyApproval`` refuses
    (which denies without a reason). A blank reason is refused before this
    reads it, for an approval the Session waits on.
    """
    if _field(result, "error", default=None) is not None:
        return None
    output = _field(result, "output", default=None)
    if _field(output, "decision", default=None) != "deny":
        return None
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        DenyApproval,
    )

    try:
        answer = DenyApproval.model_validate(output)
    except ValidationError:
        return None
    return answer.reason


def _approval_result_decision_type(
    result: object, *, approval_waiting: bool = False
) -> str | None:
    if _field(result, "error", default=None) is not None:
        return None
    output = _field(result, "output", default=None)
    if output is None:
        return None
    decision = _field(output, "decision", default=None)

    if isinstance(decision, str):
        from mistralai_vibe_local_harness.session_api.app_server.session.models import (
            AllowApproval,
            DenyApproval,
        )
        from mistralai_vibe_local_harness.session_api.app_server.session.models.callbacks import (
            BLANK_DENY_REASON_ERROR,
        )

        try:
            answer = (
                AllowApproval.model_validate(output)
                if decision == "allow"
                else DenyApproval.model_validate(output)
            )
        except ValidationError as error:
            blank_reason = next(
                (
                    item
                    for item in error.errors()
                    if item["type"] == BLANK_DENY_REASON_ERROR
                ),
                None,
            )
            # A plain deny would drop the reason the client sent without a word.
            if approval_waiting and blank_reason is not None:
                raise HarnessCallbackRejectedError(
                    _required_str(result, "callback_id"), blank_reason["msg"]
                ) from None
            return None

        # Vibe's session grants can cover a whole tool, not only matching arguments.
        if (
            approval_waiting
            and isinstance(answer, AllowApproval)
            and answer.scope != "once"
        ):
            raise HarnessCallbackRejectedError(
                _required_str(result, "callback_id"),
                "Approval scope 'session' is not supported by the local runtime. "
                'Answer with {"decision":"allow","scope":"once"} or {"decision":"deny"}.',
            )

        if (
            approval_waiting
            and isinstance(answer, AllowApproval)
            and answer.allow_outside_default_scope
        ):
            raise HarnessCallbackRejectedError(
                _required_str(result, "callback_id"),
                "Allowing calls outside default scope is not supported by the local runtime. "
                'Answer with {"decision":"allow","scope":"once"} or {"decision":"deny"}.',
            )

        if (
            isinstance(answer, DenyApproval)
            or answer.scope != "once"
            or answer.allow_outside_default_scope
        ):
            return ApprovalGrant.DENY

        return ApprovalGrant.ONCE

    decision_type = _field(decision, "type", default=None)
    return decision_type if isinstance(decision_type, str) else None


def _str_field(value: object, name: str) -> str | None:
    field = _field(value, name, default=None)
    return field if isinstance(field, str) else None


def _field(value: object, name: str, default: object = ...) -> object:
    if isinstance(value, dict):
        if name in value:
            return value[name]
        parts = name.split("_")
        camel = parts[0] + "".join(part.title() for part in parts[1:])
        if camel in value:
            return value[camel]
    if hasattr(value, name):
        return getattr(value, name)
    if default is not ...:
        return default
    raise ValueError(f"Missing required callback field: {name}")


def _json_value(value: object) -> JsonValue:
    if hasattr(value, "model_dump"):
        dumped = cast(Any, value).model_dump(mode="json", by_alias=True)
        return cast(JsonValue, dumped)
    return cast(JsonValue, value)


def _required_str(params: object, field: str) -> str:
    value = _field(params, field, default=None)
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} is required")
    return value


_UNGIVEN_INTERRUPT_REASON = "client interrupt"
"""The reason recorded for an interrupt request that carries none."""


def _interrupt_reason(params: object) -> str:
    reason = _field(params, "reason", default=None)
    return reason if isinstance(reason, str) and reason else _UNGIVEN_INTERRUPT_REASON


def _held_by_open_callback(status_type: str | None) -> bool:
    """Whether an open callback holds a session that reports this status.

    Only a turn still in flight is held. A terminal status is newer than a
    callback that is about to close, so it is kept.
    """
    return status_type in {"running", "blocked"}


def _terminal_turn(event: JsonObject) -> tuple[str, str] | None:
    if event.get("type") != "session_state_updated":
        return None
    state = event.get("state")
    if not isinstance(state, dict):
        return None
    turn = state.get("latestTurn")
    if not isinstance(turn, dict):
        return None
    turn_id = turn.get("id")
    status = turn.get("status")
    if not isinstance(turn_id, str) or status not in {
        "completed",
        "failed",
        "interrupted",
    }:
        return None
    return turn_id, cast(str, status)


def _turn_queue_item_id(turn: object, turn_id: str) -> str | None:
    if getattr(turn, "id", None) != turn_id:
        return None
    queue_item_id = getattr(turn, "queue_item_id", None)
    return queue_item_id if isinstance(queue_item_id, str) else None


def _turn_input_entry_id(turn: object, turn_id: str) -> str | None:
    if getattr(turn, "id", None) != turn_id:
        return None
    input_entry_id = getattr(turn, "input_entry_id", None)
    return input_entry_id if isinstance(input_entry_id, str) else None


def _now_milliseconds() -> int:
    import time

    return int(time.time() * 1000)


def _binding_selects(
    binding: RustHarnessHookBinding, call: RustProvidedToolCall
) -> bool:
    """Whether the Core would dispatch ``binding`` for ``call``, as for a model call."""
    selector = binding.selector
    if isinstance(selector, RustToolKeysHookSelector):
        name = f"{call.group_name}.{call.tool_name}"
        return any(
            key.target == "provided" and key.qualified_name == name
            for key in selector.tool_keys
        )
    return True


async def _awaited[T](work: asyncio.Task[T]) -> T:
    return await work


__all__ = ["HarnessSessionSubscription", "UnifiedHarnessSessionBackend"]


def _check_core_accepts(config: RustHarnessConfig) -> None:
    """Raise ``ValueError`` when Core refuses ``config``."""
    HarnessSession.create(config.model_dump_json(by_alias=True), "[]").close()
