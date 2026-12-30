"""Process lifetime and Harness Session registry ownership."""

from __future__ import annotations

import asyncio
import builtins
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
import concurrent.futures
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, field, replace as dataclass_replace
from functools import lru_cache, partial, wraps
import inspect
from itertools import groupby
import json
import logging
import os
from pathlib import Path
import threading
import time
from types import CoroutineType
from typing import Any, Concatenate, Literal, assert_never, cast
from weakref import WeakKeyDictionary, WeakValueDictionary

from pydantic import JsonValue, TypeAdapter, ValidationError

from mistralai_vibe_local_harness import HarnessSession
from mistralai_vibe_local_harness.protocol import (
    RustBackgroundProcessNotificationSource,
    RustBlobResourceContents,
    RustContextSettings,
    RustDisabledCompactionPolicy,
    RustDisabledLargeOutputPolicy,
    RustDisabledRuntimeToolFeature,
    RustEmbeddedResourceContentBlock,
    RustEnabledRuntimeToolFeature,
    RustEvent,
    RustHarnessCapabilitySet,
    RustHarnessConfig,
    RustHarnessHookBinding,
    RustHarnessNotification,
    RustHarnessSettings,
    RustImageContentBlock,
    RustModelFacts,
    RustProgrammaticToolSettings,
    RustPromptSettings,
    RustProvidedToolCallAction,
    RustProvidedToolDefinition,
    RustReasoningPart,
    RustSessionTransition,
    RustToolGroupDefinition,
    RustToolSettings,
    RustTurnSettings,
    RustUnixCommandEnvironment,
)
from mistralai_vibe_local_harness.session_protocol import (
    APP_SERVER_SESSION_IMPLEMENTED_PROCEDURES,
    APP_SERVER_SESSION_PLUGIN_PROCEDURES,
    TURN_QUEUE_MAX_ITEMS,
    BackgroundProcessOutputRead,
    BackgroundProcessOutputResult,
    BackgroundProcessStopResult,
    BlockedSessionStatus,
    CompletedPublicTurn,
    FailedPublicTurn,
    HistoryCursor,
    IdleSessionStatus,
    InterruptedPublicTurn,
    JsonObject,
    LatestPublicHistoryPage,
    PluginInfo,
    Procedure,
    PublicSession,
    PublicSessionState,
    ResolvedPluginDefinition,
    RunningSessionStatus,
    SessionReadParams,
    SessionSnapshot,
    SessionStartParams,
    TitleSource,
    TurnQueue,
)
from mistralai_vibe_local_harness.vibe._cancellation import finish_despite_cancellation
from mistralai_vibe_local_harness.vibe._connector_actions import (
    build_connector_action_executor,
)
from mistralai_vibe_local_harness.vibe._connector_models import (
    ConnectorAuthorizationRequiredSignal,
    ConnectorGatewayFactory,
    ConnectorMetadataSource,
    ConnectorRouteSnapshot,
    ConnectorRuntimeEventSink,
    ResolvedConnectorCatalog,
    ResolvedConnectorSelection,
    identical_connector_values,
)
from mistralai_vibe_local_harness.vibe._connector_runtime import (
    ConnectorRuntime,
    plan_connector_snapshot,
)
from mistralai_vibe_local_harness.vibe._declared_tools import (
    DECLARED_TOOLS_LEFT_OUT,
    SessionClientTools,
    tool_groups_from_definitions,
)
from mistralai_vibe_local_harness.vibe._errors import (
    STORE_REQUIRES_NEWER_WRITER,
    HarnessBackgroundProcessesRunningError,
    HarnessChildSessionRequiresParentError,
    HarnessForkEntryNotFoundError,
    HarnessInvalidMigrationSourceError,
    HarnessInvalidSessionStoreError,
    HarnessNotImplementedError,
    HarnessReplayDivergenceError,
    HarnessRewindConflictError,
    HarnessSessionBusyError,
    HarnessSessionClosedDuringCutError,
    HarnessSessionDeleteError,
    HarnessSessionError,
    HarnessSessionExistsError,
    HarnessSessionNotFoundError,
    HarnessStoreRequiresNewerWriterError,
    HarnessSummaryConflictError,
    HarnessUnfinishedMigrationError,
    ReadOnlyReason,
)
from mistralai_vibe_local_harness.vibe._fact_recorder import NO_FACTS
from mistralai_vibe_local_harness.vibe._file_images import (
    file_image_content_block,
    is_file_image,
    save_imported_image,
)
from mistralai_vibe_local_harness.vibe._file_tools import FILE_SYSTEM
from mistralai_vibe_local_harness.vibe._fork import (
    SessionForkSnapshot,
    discarded_user_anchor,
    history_for_fork,
    history_user_anchor,
    holds_user_entry,
    imported_entry_id,
    injected_turn_public_anchor,
    injected_turn_public_cut,
    injected_turn_start,
    processes_started_before,
    public_fork_cut,
    turn_public_start,
)
from mistralai_vibe_local_harness.vibe._history import (
    history_window,
    materialized_history,
)
from mistralai_vibe_local_harness.vibe._http_pool import HttpTransportPool
from mistralai_vibe_local_harness.vibe._local_actions import (
    HookHandlers,
    ProvidedToolApproval,
    ProvidedToolExecutor,
    ProvidedToolExecutorFactory,
    _LocalActionState,
    foreign_binding_ids,
    has_hook_handlers,
    merge_hook_handlers,
    streams_provisional_content,
    streams_tool_output,
)
from mistralai_vibe_local_harness.vibe._mcp_actions import McpToolExecutor
from mistralai_vibe_local_harness.vibe._mcp_models import (
    MCPAuthorizationProvider,
    MCPAuthorizationRequiredSignal,
    MCPClientInfo,
    MCPDescriptorCachePolicy,
    MCPHTTPTransportPolicy,
    MCPRouteSnapshot,
    MCPRuntimeEventSink,
    MCPSamplingCompletion,
    McpStdioPoolPolicy,
    MCPTransportFactory,
    ResolvedMCPCatalog,
)
from mistralai_vibe_local_harness.vibe._mcp_pool import MCPStdioPool
from mistralai_vibe_local_harness.vibe._mcp_runtime import (
    MCPDiscoveryFlights,
    MCPRuntime,
)
from mistralai_vibe_local_harness.vibe._observability import (
    add_recovery_failure,
    add_subagent_orphan_detected,
    record_session_operation,
)
from mistralai_vibe_local_harness.vibe._process_actions import validate_process_config
from mistralai_vibe_local_harness.vibe._processes._backend import TerminalBackend
from mistralai_vibe_local_harness.vibe._processes._manager import (
    ProcessTerminalSnapshot,
    SessionProcessManager,
)
from mistralai_vibe_local_harness.vibe._processes._output import (
    ProcessOutputStore,
    written_output_bytes,
)
from mistralai_vibe_local_harness.vibe._projection import (
    HOOK_CONTEXT_META_KEY,
    HOOK_ORIGINAL_TEXT_META_KEY,
    INJECTED_META_KEY,
    LOOP_INSTRUCTIONS_META_KEY,
    OMIT_FROM_CUT_META_KEY,
    SessionProjector,
    content_is_injected,
    displayed_user_content,
    preserve_resuming_projection,
    renamed_session_state,
    settle_stalled_projection,
    with_session_preview,
)
from mistralai_vibe_local_harness.vibe._public_content import public_content_block
from mistralai_vibe_local_harness.vibe._recovery_attempts import (
    interrupted_turn_id,
    recovery_exhausted,
)
from mistralai_vibe_local_harness.vibe._request_origin import RequestInForce
from mistralai_vibe_local_harness.vibe._route_profile import default_model_facts
from mistralai_vibe_local_harness.vibe._runtime import (
    USER_QUESTION_GROUP,
    USER_QUESTION_TOOL,
    ContextReplacementRefusedError,
    DurableSessionRuntime,
    read_finished_process_output,
)
from mistralai_vibe_local_harness.vibe._runtime_config import (
    LocalRuntimeAdapterConfig,
    SessionConfig,
    SessionWorkspace,
    with_child_result_wakes,
    with_idle_start_guidance,
)
from mistralai_vibe_local_harness.vibe._session import (
    UnifiedHarnessSessionBackend,
    turn_start_response,
)
from mistralai_vibe_local_harness.vibe._session_catalog import (
    SessionCatalogEntryV1,
    SharedReadStores,
    UnifiedSessionCatalog,
    shared_session_catalog_cache,
)
from mistralai_vibe_local_harness.vibe._session_id import (
    generate_fork_session_id,
    generate_session_id,
    is_canonical_uuid,
)
from mistralai_vibe_local_harness.vibe._session_metadata import connector_metadata
from mistralai_vibe_local_harness.vibe._session_owner import read_owner, write_owner
from mistralai_vibe_local_harness.vibe._shell_tools import BASH_TIMEOUT
from mistralai_vibe_local_harness.vibe._storage import (
    ExternalImportMetadataV1,
    HeldGeneration,
    HistoryLoadPolicy,
    ImportProvenanceV1,
    InteropAssistantContentPartV1,
    InteropAssistantMessageV1,
    InteropHistoryMessageV1,
    InteropImageContentBlockV1,
    InteropToolMessageV1,
    InteropUserMessageV1,
    JournalRecordV1,
    LegacyInteropSourceV1,
    ManagedProcessV1,
    PluginLockV1,
    ProjectionDeltaRecordV1,
    ProjectionStateV1,
    RuntimeStateV3,
    SessionLease,
    SessionMetadataV1,
    SessionPin,
    SetEnvelopeOp,
    StoredSession,
    UnifiedInteropSourceV1,
    UnifiedSessionStore,
    canonical_json,
    checkpoint_messages,
    committed_history,
    compute_projection_delta,
    empty_runtime_state,
    history_fingerprint,
    history_from_checkpoint,
    session_is_live,
)
from mistralai_vibe_local_harness.vibe._subagents._closed_log import (
    ClosedSubagentLog,
    known_child_records,
)
from mistralai_vibe_local_harness.vibe._subagents._configuration import (
    LocalChildSessionBinding,
    ResolvedSubagentConfiguration,
    advertise_bound_agent_types,
    child_config,
    connector_policy_digest_of,
    require_comparable_connector_authority,
    resolve_declared_agent_types,
    resolve_subagent_configuration,
)
from mistralai_vibe_local_harness.vibe._subagents._controller import (
    ChildInterruptResult,
    ChildMessageResult,
    SubagentController,
)
from mistralai_vibe_local_harness.vibe._subagents._host import (
    ChildCommandAdmission,
    ChildHostClosedError,
    ChildSessionHandle,
    ResolvedChildSessionBinding,
)
from mistralai_vibe_local_harness.vibe._subagents._models import (
    ChildGenerationRef,
    ChildSessionRecord,
    ChildTurnOutcome,
    CloseRunningTarget,
    CompletedChildTurnOutcome,
    DeletingSessionTree,
    FailedChildTurnOutcome,
    InterruptedChildTurnOutcome,
    InterruptTarget,
    RootSessionIdentity,
    RunningChild,
    SessionIdentity,
    SpawnTarget,
    SubagentFailure,
    SubagentRuntimeState,
    SubagentSessionIdentity,
    running_child_turn_ids,
)
from mistralai_vibe_local_harness.vibe._summary_checkpoint import (
    SUMMARY_CHECKPOINT_KIND,
    SummaryCheck,
    SummaryCheckpointDetails,
    SummaryScope,
)
from mistralai_vibe_local_harness.vibe._tool_schemas import (
    TOOL_SCHEMA_NOT_OBJECT,
    ToolsLeftOutSignal,
)
from mistralai_vibe_local_harness.vibe.plugins import (
    PluginPackageStore,
    PluginPackageStorePolicy,
    PluginRestoreDiagnostic,
    PluginRestoreDiagnosticCode,
    PluginRestoreError,
    SessionPluginBinder,
    SessionPluginBinding,
    SessionPluginProvider,
    empty_plugin_binding,
)


@dataclass(frozen=True, slots=True)
class LegacySessionReference:
    session_id: str
    cwd: str


@dataclass(frozen=True, slots=True)
class LegacyImportSource:
    state: Literal["absent", "quiescent", "recoverable", "invalid"]
    reference: LegacySessionReference | None = None
    store_revision: str | None = None
    history: list[JsonObject] | None = None
    active_model: str | None = None
    agent_name: str | None = None
    approval_policy: str | None = None
    reasoning_effort: str | None = None
    completion_catalogue: str | None = None
    refused_image_limit: str | None = None
    error: str | None = None

    def pin(self, pin: SessionPin) -> str | None:
        return getattr(self, pin.value)

    def pin_values(self) -> dict[str, str | None]:
        """The imported pins as constructor kwargs, so propagation copies them as a set."""
        return {pin.value: getattr(self, pin.value) for pin in SessionPin}


@dataclass(frozen=True, slots=True)
class ExternalCommittedHistory:
    """A completed conversation imported from another coding harness."""

    harness: str
    session_id: str
    cwd: str
    history: list[JsonObject]
    source_cwd: str | None = None
    title: str | None = None
    created_at: int | None = None


type LegacySourceLoader = Callable[[str], LegacyImportSource]
type LegacySourceResolver = Callable[[str], LegacySessionReference | None]


_INTEROP_HISTORY_ADAPTER = TypeAdapter(list[InteropHistoryMessageV1])

logger = logging.getLogger(__name__)
_SHORT_SESSION_ID_LENGTH = 8
_UNSETTLED_REASONS_BUDGET = 120
# A page past the first reuses any sweep that started or finished at most this
# long ago, while the set of stored sessions is unchanged, so a listing paged at
# once costs one sweep however many pages it has, however long that sweep took.
_LISTING_REUSE_SECONDS = 5.0
# A first page reuses a sweep this recent, so a burst of listings shares one.
# Sessions open in this process are read again from memory on reuse, and a
# change marked through ``mark_changed`` (``_changes_stored_sessions`` methods,
# session closes) shows on the next listing.
_FIRST_PAGE_REUSE_SECONDS = 1.0
# A first page answers at once from the last finished sweep if it started at
# most this long ago, and refreshes it in the background. Changes this process
# made are read again first; another process's changes show once a refresh has
# run, so at most this much later, since a sweep reads every session after it
# starts. Past the bound, a listing waits for a sweep that started within it,
# running or new: when sweeps take nearly this long, listings wait for one.
# Later pages may still reuse their first page's sweep (_LISTING_REUSE_SECONDS).
_ANSWER_FROM_LAST_SWEEP_SECONDS = 30.0
_PROCESS_OUTPUT_TARGET_BYTES = 500 * 1024 * 1024
# Headroom so live output does not trigger another full sweep right after a prune.
_PROCESS_OUTPUT_PRUNE_FRACTION = 0.8
_LEASE_RETRY_DELAY_SECONDS = 0.01
_PROCESS_OUTPUT_CLEANUP_DEBOUNCE_SECONDS = 5.0
# Output written by other processes sharing the storage root is invisible to
# this process's byte counter, so every measurement, the record a sweep leaves
# included, is trusted for at most this long.
_PROCESS_OUTPUT_REMEASURE_SECONDS = 300.0
_USER_DISPLAY_CONTENT_META_KEY = "vibe.userDisplayContent"
_LEFT_TURN_INTERRUPTED = "Interrupted after the app server restarted"
_REASONING_PAYLOADS_META_KEY = "vibe_reasoning_payloads"


@dataclass(frozen=True, slots=True)
class HarnessSessionListItem:
    session: PublicSession
    cwd: str | None
    origin_cwd: str | None = None
    started_by_session_id: str | None = None
    active_model: str | None = None
    reasoning_effort: str | None = None
    read_only_reason: ReadOnlyReason | None = None


@dataclass(frozen=True, slots=True)
class _ConnectorAuthority:
    """The connector catalog and selection a Host serves, with their policy
    digest and the gateway factory that opens them.

    The digest is computed from exactly these inputs, and all four are
    replaced together, so a reader always finds a digest and a gateway factory
    that match its catalog.
    """

    catalog: ResolvedConnectorCatalog
    selection: ResolvedConnectorSelection
    gateway_authority_digest: str | None
    policy_digest: str | None
    gateway_factory: ConnectorGatewayFactory

    @classmethod
    def of(
        cls,
        catalog: ResolvedConnectorCatalog,
        selection: ResolvedConnectorSelection,
        gateway_authority_digest: str | None,
        gateway_factory: ConnectorGatewayFactory,
    ) -> _ConnectorAuthority:
        return cls(
            catalog,
            selection,
            gateway_authority_digest,
            None
            if gateway_authority_digest is None
            else connector_policy_digest_of(
                catalog, selection, gateway_authority_digest
            ),
            gateway_factory,
        )

    def serves(
        self,
        catalog: ResolvedConnectorCatalog,
        selection: ResolvedConnectorSelection,
        gateway_authority_digest: str | None,
    ) -> bool:
        return (
            self.gateway_authority_digest == gateway_authority_digest
            and identical_connector_values(self.selection, selection)
            and identical_connector_values(self.catalog, catalog)
        )


@dataclass(frozen=True, slots=True)
class _LiveListing:
    session: PublicSession
    runtime: DurableSessionRuntime | None
    holds_left_turn: bool = False
    unsaved_metadata: SessionMetadataV1 | None = None
    # Not on disk until the first save stamps it.
    unsaved_owner: JsonValue = None


@dataclass(frozen=True, slots=True)
class HarnessSessionListResult:
    items: tuple[HarnessSessionListItem, ...]
    continue_session_id: str | None
    next_cursor: str | None = None
    previous_cursor: str | None = None

    @property
    def sessions(self) -> tuple[PublicSession, ...]:
        return tuple(item.session for item in self.items)


@dataclass(frozen=True, slots=True)
class HarnessSessionReadResult:
    snapshot: SessionSnapshot
    cwd: str | None
    started_by_session_id: str | None
    read_only_reason: ReadOnlyReason | None = None
    child_records: tuple[ChildSessionRecord, ...] = ()
    """The subagents of a stored Session read closed; none for an open one."""


@dataclass(frozen=True, slots=True)
class HarnessSessionForkResult:
    source_session_id: str
    session: UnifiedHarnessSessionBackend


@dataclass(frozen=True, slots=True)
class HarnessSessionDeleteResult:
    root_session_id: str
    deleted_session_ids: tuple[str, ...]


@dataclass(slots=True)
class _TreeDeletionLeases:
    root: SessionLease
    children: dict[str, SessionLease]


@dataclass(frozen=True, slots=True)
class _OutputUnderTarget:
    """A walk counted this much stored output, under the target."""

    stored_bytes: int


@dataclass(frozen=True, slots=True)
class _OutputOverTarget:
    """A walk found more than the target, or could not measure a Session's output.

    Every Host of this process then sweeps without walking again, until a sweep
    ends or the measurement ages; another process sweeping the same store does
    not reset it, which costs at most one extra sweep here.
    """


@dataclass(frozen=True, slots=True)
class _OutputSwept:
    """A sweep ran; what it left is not counted.

    What it could not prune (output of running processes, or of Sessions another
    process holds) stays until they finish, so the sweep is trusted without a
    count, deliberately, until the measurement ages or this process writes past
    the prune headroom.
    """


type _ProcessOutputState = _OutputUnderTarget | _OutputOverTarget | _OutputSwept


@dataclass(frozen=True, slots=True)
class _ProcessOutputMeasurement:
    storage_root: Path
    state: _ProcessOutputState
    written_bytes_before: int
    measured_at: float

    def may_exceed_target(self, written_bytes: int, now: float) -> bool | None:
        """True when a walk found output over the target, False when it stays
        under it or a recent sweep covers it, None when it needs a walk.
        """
        if now - self.measured_at >= _PROCESS_OUTPUT_REMEASURE_SECONDS:
            return None
        written_since = written_bytes - self.written_bytes_before
        match self.state:
            case _OutputOverTarget():
                return True
            case _OutputSwept():
                # A sweep leaves at most the prune level of what it can prune.
                headroom = _PROCESS_OUTPUT_TARGET_BYTES - _process_output_prune_to()
                return None if written_since > headroom else False
            case _OutputUnderTarget(stored_bytes=stored_bytes):
                if stored_bytes + written_since > _PROCESS_OUTPUT_TARGET_BYTES:
                    return None
                return False
            case _:
                assert_never(self.state)


def _process_output_prune_to() -> float:
    return _PROCESS_OUTPUT_TARGET_BYTES * _PROCESS_OUTPUT_PRUNE_FRACTION


def _output_state(stored_bytes: int | None) -> _ProcessOutputState:
    return (
        _OutputOverTarget()
        if stored_bytes is None
        else _OutputUnderTarget(stored_bytes)
    )


@dataclass(slots=True)
class _LoadedSessionEntry:
    session: UnifiedHarnessSessionBackend
    attachments: int
    maintenance_pins: int = 0
    close_requested: bool = False
    state: Literal["open", "evicting", "closing"] = "open"
    closed: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass(frozen=True, slots=True)
class _OwnedCleanupClaim:
    session_id: str
    maintenance: asyncio.Event
    lease: SessionLease


@dataclass(frozen=True, slots=True)
class _PinnedCleanupClaim:
    session_id: str
    entry: _LoadedSessionEntry


type _CleanupSessionClaim = _OwnedCleanupClaim | _PinnedCleanupClaim
type _PruneCandidate = tuple[str, str, str, int]


@dataclass(slots=True)
class _ProvenRestore:
    """A generation proven to open, with the Core that opened it still live."""

    stored: StoredSession
    config: RustHarnessConfig
    core: HarnessSession | None
    transitions: tuple[RustSessionTransition, ...]

    def take_core(self) -> tuple[HarnessSession, tuple[RustSessionTransition, ...]]:
        core, self.core = self.core, None
        if core is None:
            raise RuntimeError("The proven Core was already taken")
        return core, self.transitions

    def discard(self) -> None:
        core, self.core = self.core, None
        if core is not None:
            core.close()


@dataclass(slots=True)
class _LoadingSession:
    identity: tuple[object, ...]
    completed: asyncio.Future[tuple[str | None, BaseException | None]]


def _running_child_turn_ids(stored: StoredSession) -> frozenset[str]:
    return running_child_turn_ids(stored.runtime_state.subagents)


def _left_turn_id(stored: StoredSession) -> str | None:
    """The turn a stopped process left in this root's tree: the root's own, else
    a running subagent's.
    """
    turn_id = interrupted_turn_id(stored)
    if turn_id is not None:
        return turn_id
    return min(_running_child_turn_ids(stored), default=None)


class _SessionAttachment:
    def __init__(
        self,
        session: UnifiedHarnessSessionBackend,
        detach: Callable[[UnifiedHarnessSessionBackend], Awaitable[None]],
        close: Callable[[UnifiedHarnessSessionBackend], Awaitable[None]],
    ) -> None:
        self._session = session
        self._detach = detach
        self._close = close
        self._closed = False
        self._ended_left_turn = False

    @property
    def session_id(self) -> str:
        return self._session.session_id

    @property
    def ended_left_turn(self) -> bool:
        """Whether this attachment's resume ended the left turn: another
        resume of the same session may have, or not.
        """
        return self._ended_left_turn

    @property
    def cwd(self) -> str | None:
        return self._session.cwd

    async def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._detach(self._session)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._close(self._session)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)


def _extend_subagent_bindings(
    configured: ResolvedSubagentConfiguration | None,
    adapter: LocalRuntimeAdapterConfig | None,
    plugins: SessionPluginBinding | None,
) -> ResolvedSubagentConfiguration | None:
    # Takes its inputs rather than reading ``self``: promotion resolves under
    # the configuration a session was created with, not the host's latest.
    if (
        configured is None
        or adapter is None
        or plugins is None
        or not (plugins.agent_profiles or plugins.rejected_agent_types)
    ):
        return configured
    return resolve_declared_agent_types(
        configured,
        adapter,
        plugins.agent_profiles,
        plugins.agent_permission_resolvers,
        plugins.rejected_agent_types,
    )


def _fork_live_session_config(
    source: UnifiedHarnessSessionBackend,
    target: SessionConfig | None,
    runtime_template: RustHarnessConfig,
    adapter_template: LocalRuntimeAdapterConfig | None,
) -> SessionConfig | None:
    """Keep live source configuration while rebinding fork-owned runtime ports."""
    source_local = source.adapter_config
    if source_local is None:
        return target
    if target is None:
        target_core = runtime_template
        target_local = adapter_template or source_local
        target_workspace = source_local.workspace
    else:
        target_core = target.core
        target_local = target.local
        target_workspace = target.local.workspace
    return SessionConfig(
        core=source._fork_configuration_over(target_core),
        local=source_local.forked_with(
            workspace=target_workspace, ports=target_local.fork_ports()
        ),
    )


type _ListedRow = tuple[PublicSession, SessionMetadataV1, SessionIdentity]


def _changes_stored_sessions[**P, R](
    session_id_parameter: str | None,
) -> Callable[
    [
        Callable[
            Concatenate[UnifiedHarnessSessionBackendHost, P], CoroutineType[Any, Any, R]
        ]
    ],
    Callable[
        Concatenate[UnifiedHarnessSessionBackendHost, P], CoroutineType[Any, Any, R]
    ],
]:
    """Mark a Host method that changes what a listing shows, so the next
    listing reads that change. With ``session_id_parameter`` (an id, or a
    handle with a ``session_id``), the session it names is read again;
    without one, or with a short id, no catalogue sweep
    taken before the change answers a later listing. Changes to the set of
    stored sessions and to sessions open in this process need no mark.
    """

    def decorate(
        method: Callable[
            Concatenate[UnifiedHarnessSessionBackendHost, P], CoroutineType[Any, Any, R]
        ],
    ) -> Callable[
        Concatenate[UnifiedHarnessSessionBackendHost, P], CoroutineType[Any, Any, R]
    ]:
        signature = inspect.signature(method)

        @wraps(method)
        async def changing(
            host: UnifiedHarnessSessionBackendHost, *args: P.args, **kwargs: P.kwargs
        ) -> R:
            try:
                return await method(host, *args, **kwargs)
            finally:
                named = (
                    signature.bind(host, *args, **kwargs).arguments.get(
                        session_id_parameter
                    )
                    if session_id_parameter is not None
                    else None
                )
                named = getattr(named, "session_id", named)
                host._session_catalog().mark_changed(
                    named
                    if isinstance(named, str) and len(named) > _SHORT_SESSION_ID_LENGTH
                    else None
                )

        return changing

    return decorate


def _closed_session_loader(
    session: UnifiedHarnessSessionBackend,
) -> Callable[[], StoredSession] | None:
    # Return the store loader rather than the runtime so shutdown and the
    # background thread running remember_closed never retain the closed runtime.
    # Only a catalogue optimization depends on it, so it never fails a close.
    try:
        if session.ephemeral:
            return None
        _public, runtime = session._listing_for_host()
        return None if runtime is None else runtime.stored_session_loader()
    except Exception:
        logger.debug(
            "Could not take a closing session's store loader",
            extra={"session_id": session.session_id},
            exc_info=True,
        )
        return None


def _listed_to(
    rows: list[_ListedRow],
    owner: JsonValue,
    stamped: Callable[[str], JsonValue],
    *,
    interrupted: bool,
) -> list[_ListedRow]:
    """The rows `owner` is listed: for `interrupted`, the roots it stamped;
    otherwise those no other owner stamped.
    """
    if interrupted:
        return [
            row
            for row in rows
            if _offers_left_turns(owner, stamped(row[1].root_session_id or row[0].id))
        ]
    if owner is None:
        return rows
    return [
        row
        for row in rows
        if (stamp := stamped(row[1].root_session_id or row[0].id)) == owner
        or stamp is None
    ]


def _offers_left_turns(owner: JsonValue, stamp: JsonValue) -> bool:
    """Whether a listing for ``owner`` offers the turns left in a root stamped
    ``stamp``.
    """
    return owner is not None and stamp == owner


def _live_listed_rows(
    live_sessions: Mapping[str, _LiveListing], session_ids: Sequence[str] | None
) -> tuple[list[_ListedRow], set[str]]:
    # A live session without a lease-held load is left to the catalogue.
    rows: list[_ListedRow] = []
    held: set[str] = set()
    for session_id, live in live_sessions.items():
        unsaved = live.unsaved_metadata
        if unsaved is not None:
            # Only an unsaved root lists: an unsaved fork waits for its first
            # save, as before, since a root identity must name itself.
            if unsaved.root_session_id == session_id and (
                session_ids is None or session_id in session_ids
            ):
                rows.append((
                    live.session,
                    unsaved,
                    RootSessionIdentity(
                        session_id=session_id, root_session_id=session_id
                    ),
                ))
            continue
        runtime = live.runtime
        generation = runtime.held_generation() if runtime is not None else None
        if runtime is None or generation is None:
            continue
        held.add(session_id)
        if session_ids is not None and session_id not in session_ids:
            continue
        stored = generation.session
        rows.append((
            live.session,
            stored.runtime_state.session_metadata,
            stored.runtime_state.identity,
        ))
    return rows, held


def _is_stamped_or_unstored(session_root: Path) -> bool:
    return (
        not (session_root / "CURRENT").is_file() or read_owner(session_root) is not None
    )


def _left_a_turn(stored: StoredSession) -> bool:
    """Whether a stopped process left a turn running in this root's tree."""
    if interrupted_turn_id(stored) is not None:
        return True
    subagents = stored.runtime_state.subagents
    return any(
        isinstance(child.state, RunningChild)
        for child in (subagents.children.values() if subagents is not None else ())
    )


def _interrupted_roots(
    rows: list[_ListedRow],
    stalled: set[str],
    exhausted: set[str],
    live_sessions: Mapping[str, _LiveListing],
) -> list[_ListedRow]:
    """The roots a process that stopped or died left with a turn running in
    their tree, unless a turn in that tree was recovered too often already.

    A child only runs under its root, so a child left mid-turn names its root:
    resuming the root is what carries the child on. A root this process opened
    for another owner still keeps its turn for its own.
    """

    def roots_of(session_ids: set[str]) -> set[str]:
        return {
            metadata.root_session_id or public.id
            for public, metadata, _identity in rows
            if public.id in session_ids
        }

    roots = roots_of(stalled) - roots_of(exhausted)
    return [
        row
        for row in rows
        if row[0].id in roots
        and (row[0].id not in live_sessions or live_sessions[row[0].id].holds_left_turn)
        and not isinstance(row[2], SubagentSessionIdentity)
    ]


def _bind_local_actions(
    runtime: DurableSessionRuntime,
    action_adapter: _LocalActionState,
    publish_event: Callable[[JsonObject], None],
) -> None:
    runtime.configure_action_executor(
        action_adapter.execute, action_adapter.take_approval_record
    )
    action_adapter.bind_post_tool_approvals(runtime.approval_for_post_tool)
    runtime.configure_llm_call_observer(action_adapter.record_llm_iteration)
    _bind_runtime_reads(action_adapter, runtime)
    action_adapter.bind_notice_sink(runtime.append_public_history_entries)
    action_adapter.bind_classification_sink(publish_event)
    action_adapter.bind_gate_sink(publish_event, runtime.effect_entry_id)


def _subagents_enabled(config: RustHarnessConfig) -> bool:
    return isinstance(config.settings.tools.subagents, RustEnabledRuntimeToolFeature)


def _require_comparable_subagent_connectors(
    config: RustHarnessConfig | None,
    adapter_config: LocalRuntimeAdapterConfig | None,
    connector_catalog: ResolvedConnectorCatalog | None,
    connector_selection: ResolvedConnectorSelection | None,
    connector_gateway_authority_digest: str | None,
) -> None:
    # Resolution is deferred, so a configure call refuses, before storing it, the one input resolution rejects.
    if config is None or adapter_config is None or not _subagents_enabled(config):
        return
    require_comparable_connector_authority(
        connector_catalog, connector_selection, connector_gateway_authority_digest
    )


@dataclass(frozen=True, slots=True)
class _SubagentSnapshot:
    """The template, bindings and adapter from one lock acquisition."""

    template: RustHarnessConfig
    configuration: ResolvedSubagentConfiguration | None
    adapter: LocalRuntimeAdapterConfig | None


@dataclass(frozen=True, slots=True)
class _SubagentInputs:
    """The Host inputs a subagent resolution reads, taken together under the lock."""

    mcp_catalog: ResolvedMCPCatalog | None
    connector_catalog: ResolvedConnectorCatalog | None
    connector_selection: ResolvedConnectorSelection | None
    connector_gateway_authority_digest: str | None
    connector_policy_digest: str | None
    root_only_tools: Collection[str]


class UnifiedHarnessSessionBackendHost:  # noqa: PLR0904 - implements the app-server host surface
    def __init__(  # noqa: PLR0915 - one field per Host collaborator
        self,
        storage_root: Path | None = None,
        *,
        history_policy: HistoryLoadPolicy | None = None,
        http_transport_pool: HttpTransportPool | None = None,
        plugin_store_policy: PluginPackageStorePolicy | None = None,
    ) -> None:
        self._storage_root = storage_root or _default_storage_root()
        self._history_policy = history_policy or HistoryLoadPolicy()
        self._http_transport_pool = http_transport_pool
        self._plugin_store_policy = plugin_store_policy
        self._catalog_cache = shared_session_catalog_cache(self._storage_root)
        self._read_store_owner = object()
        self._sessions: dict[str, _LoadedSessionEntry] = {}
        # By root Session: the owner its next store write stamps.
        self._owners: dict[str, JsonValue] = {}
        # By root Session opened for another owner: the plugins its held turn
        # carries on with once its owner opens it.
        self._held_plugins: dict[str, SessionPluginBinding | None] = {}
        self._loading_sessions: dict[str, _LoadingSession] = {}
        self._maintenance_sessions: dict[str, asyncio.Event] = {}
        self._registry_lock = asyncio.Lock()
        self._legacy_source_loader: LegacySourceLoader | None = None
        self._legacy_source_resolver: LegacySourceResolver | None = None
        self._runtime_config_template_value = _core_config("runtime-template")
        self._adapter_config_template: LocalRuntimeAdapterConfig | None = None
        self._configured_runtime_config: RustHarnessConfig | None = None
        self._configured_adapter_config: LocalRuntimeAdapterConfig | None = None
        self._hook_handlers = HookHandlers()
        self._provided_tool_groups: dict[str, _ProvidedToolGroup] = {}
        self._plugin_provider: SessionPluginProvider | None = None
        self._plugin_store: PluginPackageStore | None = None
        self._requested_plugins: tuple[ResolvedPluginDefinition, ...] = ()
        self._mcp_catalog: ResolvedMCPCatalog | None = None
        self._mcp_open_from_cache = False
        self._mcp_discovery_flights: MCPDiscoveryFlights | None = None
        self._mcp_authorization_provider: MCPAuthorizationProvider | None = None
        self._mcp_cache_root = self._storage_root / "mcp-descriptors"
        self._mcp_cache_policy = MCPDescriptorCachePolicy()
        self._mcp_http_transport_policy = MCPHTTPTransportPolicy(
            http_transport_pool=http_transport_pool
        )
        self._mcp_sampling_completion: MCPSamplingCompletion | None = None
        self._mcp_principal_scope: str = ""
        self._mcp_transport_factory: MCPTransportFactory | None = None
        self._mcp_stdio_client_info: MCPClientInfo | None = None
        self._mcp_stdio_pool_policy: McpStdioPoolPolicy | None = None
        self._borrowed_mcp_stdio_pool: MCPStdioPool | None = None
        self._mcp_stdio_pool: MCPStdioPool | None = None
        self._retired_mcp_stdio_pools: list[MCPStdioPool] = []
        # Guards the two fields above. ``_stdio_pool`` runs on ``asyncio.to_thread``
        # worker threads during session creation, so overlapping creates can otherwise
        # each build a pool and orphan one; an ``asyncio.Lock`` cannot serialise work
        # off the loop thread.
        self._mcp_stdio_pool_lock = threading.Lock()
        self._connector_authority: _ConnectorAuthority | None = None
        self._connector_configures_started = 0
        self._connector_configure_committed = 0
        self._subagent_configuration_value: ResolvedSubagentConfiguration | None = None
        # A cache, with ``_runtime_config_template_value``: read both only through
        # ``_resolved_subagents``, which resolves them once after the runtime,
        # adapter, provided-tool, MCP or connector inputs mark them stale. The
        # lock covers those inputs too: session creation reads from worker threads.
        self._subagent_configuration_stale = False
        self._subagent_configuration_lock = threading.Lock()
        # What each live controller was last pinned under, before plugin
        # extension. A plugin re-pin must extend exactly this: the session's
        # adapter and the Host-global one both drift from it without moving the
        # controller's ceiling.
        self._subagent_pins: WeakKeyDictionary[
            SubagentController,
            tuple[ResolvedSubagentConfiguration, LocalRuntimeAdapterConfig],
        ] = WeakKeyDictionary()
        # Roots whose subagent controller is open but which are not registered yet.
        # Restoring a root reopens its unsettled children before the root itself is
        # registered, and each child takes its hooks from that root.
        self._opening_parents: WeakValueDictionary[
            str, UnifiedHarnessSessionBackend
        ] = WeakValueDictionary()
        self._child_lock = asyncio.Lock()
        self._tree_deletion_leases: dict[str, _TreeDeletionLeases] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._cleanup_task: asyncio.Task[None] | None = None
        self._cleanup_requested = False
        self._cleanup_finished_at: float | None = None
        self._orphan_diagnostic_tasks: dict[str, asyncio.Task[None]] = {}
        self._closed = False

    @property
    def harness_kind(self) -> Literal["unified"]:
        return "unified"

    def configure_storage(self, storage_root: str | os.PathLike[str]) -> None:
        root = Path(storage_root).expanduser().resolve()
        if self._live_session_ids() and root != self._storage_root:
            raise RuntimeError("cannot change storage root while sessions are bound")
        if root != self._storage_root:
            self._catalog_cache = shared_session_catalog_cache(root)
            if (
                self._plugin_store is not None
                and self._plugin_store.root.expanduser().resolve(strict=False)
                != (root / "plugins").resolve(strict=False)
            ):
                self._plugin_store = None
        self._storage_root = root

    def configure_legacy_source_loader(self, loader: LegacySourceLoader) -> None:
        self._legacy_source_loader = loader

    def configure_legacy_source_resolver(self, resolver: LegacySourceResolver) -> None:
        self._legacy_source_resolver = resolver

    def configure_runtime(
        self,
        config: RustHarnessConfig,
        adapter_config: LocalRuntimeAdapterConfig | None = None,
    ) -> None:
        with self._subagent_configuration_lock:
            if adapter_config is not None:
                validate_process_config(adapter_config)
                if (
                    adapter_config.process_authority != "disabled"
                    and config.settings.tools.background_processes.mode == "enabled"
                    and config.settings.tools.command_environment.mode
                    != adapter_config.command_environment
                ):
                    raise ValueError(
                        "Core and Runtime command environments do not match"
                    )
            authority = self._connector_authority
            _require_comparable_subagent_connectors(
                config,
                adapter_config,
                authority.catalog if authority is not None else None,
                authority.selection if authority is not None else None,
                authority.gateway_authority_digest if authority is not None else None,
            )
            if (
                adapter_config is not None
                and adapter_config.http_transport_pool is None
                and self._http_transport_pool is not None
            ):
                adapter_config = dataclass_replace(
                    adapter_config, http_transport_pool=self._http_transport_pool
                )
            self._configured_runtime_config = config
            self._configured_adapter_config = adapter_config
            if adapter_config is not None:
                self._adapter_config_template = adapter_config
            self._subagent_configuration_stale = True

    def configure_plugins(
        self,
        provider: SessionPluginProvider,
        requested: Sequence[ResolvedPluginDefinition] = (),
        *,
        store: PluginPackageStore | None = None,
    ) -> None:
        """Install the plugin seam and the set every new session pins.

        The request is separate from the provider on purpose: a provider that
        authored its own request could quietly pin something the caller never
        asked for, and there would be nothing to audit it against.
        """
        self._plugin_provider = provider
        self._requested_plugins = tuple(requested)
        if store is not None:
            self._plugin_store = store

    def implemented_procedures(self) -> tuple[Procedure, ...]:
        """The Session procedures this Host serves, for ``app_server/info``.

        The plugin namespace is advertised only once a provider is installed.
        Without one there is nothing to read and nothing to reload, and a
        Client that saw the procedures advertised would reasonably show a
        plugin surface that answers with an empty catalogue forever.
        """
        if self._plugin_provider is None:
            return APP_SERVER_SESSION_IMPLEMENTED_PROCEDURES
        return (
            *APP_SERVER_SESSION_IMPLEMENTED_PROCEDURES,
            *APP_SERVER_SESSION_PLUGIN_PROCEDURES,
        )

    def configure_hook_handlers(self, hook_handlers: HookHandlers) -> None:
        """Register the Host-wide Runtime hook bodies, keyed by binding ID.

        Isolation is per session: a session runs a hook only when its Core carries the
        matching binding (see ``start`` and ``_runtime_config``). Handlers for bindings a
        session does not have are never consulted, so the registry can be Host-global.
        """
        self._hook_handlers = hook_handlers

    def configure_provided_tool_executor(
        self,
        group_names: Sequence[str],
        factory: ProvidedToolExecutorFactory,
        *,
        mode: ProvidedToolApproval | None = None,
        root_only: Collection[str] = (),
    ) -> None:
        """Route an embedder's own provided-tool groups to its own executor.

        Registered groups are routed ahead of the connector and MCP executors, and
        get an executor even in a session that has neither. The factory runs once per
        session; registering a name twice replaces the earlier entry. ``mode`` pins
        these groups' approval bar, overriding ``config.provided_tool_mode``; pass a
        mapping keyed by tool name when one group's tools do not share a bar.
        ``root_only`` names tools of these groups that root Sessions advertise and
        subagents never see.
        """
        group = _ProvidedToolGroup(
            factory=factory, mode=mode, root_only=frozenset(root_only)
        )
        with self._subagent_configuration_lock:
            for name in group_names:
                self._provided_tool_groups[name] = group
            self._subagent_configuration_stale = True

    def configure_mcp(  # noqa: PLR0913 - keyword-only MCP runtime seams
        self,
        catalog: ResolvedMCPCatalog,
        authorization_provider: MCPAuthorizationProvider,
        *,
        cache_root: str | os.PathLike[str] | None = None,
        cache_policy: MCPDescriptorCachePolicy | None = None,
        http_transport_policy: MCPHTTPTransportPolicy | None = None,
        sampling_completion: MCPSamplingCompletion | None = None,
        transport_factory: MCPTransportFactory | None = None,
        open_from_cache: bool = False,
        discovery_flights: MCPDiscoveryFlights | None = None,
        stdio_pool: MCPStdioPool | None = None,
        stdio_client_info: MCPClientInfo | None = None,
        stdio_pool_policy: McpStdioPoolPolicy | None = None,
        principal_scope: str | None = None,
    ) -> None:
        """Install the MCP catalog every session opened from now on resolves.

        With ``open_from_cache`` a root session opens on cached descriptors
        only, and the caller discovers the rest through
        ``discover_pending_mcp``, so a slow server never holds up opening one.

        With ``discovery_flights`` the sessions given the same instance, on
        this host or on others in the process, contact a server once when they
        discover it at the same time with the same credential, and share the
        outcome.

        With ``stdio_pool`` this Host borrows the caller-owned pool without
        closing it on Host shutdown; omitted, it falls back to a Host-owned
        pool configured with ``stdio_pool_policy``. ``stdio_client_info``
        overrides the built-in handshake identity, not a custom factory's.
        """
        self._mcp_open_from_cache = open_from_cache
        self._mcp_discovery_flights = discovery_flights
        self._mcp_authorization_provider = authorization_provider
        if cache_root is not None:
            self._mcp_cache_root = Path(cache_root).expanduser().resolve()
        if cache_policy is not None:
            self._mcp_cache_policy = cache_policy
        if http_transport_policy is not None:
            if (
                http_transport_policy.http_transport_pool is None
                and self._http_transport_pool is not None
            ):
                http_transport_policy = dataclass_replace(
                    http_transport_policy, http_transport_pool=self._http_transport_pool
                )
            self._mcp_http_transport_policy = http_transport_policy
        with self._mcp_stdio_pool_lock:
            self._borrowed_mcp_stdio_pool = stdio_pool
            next_policy = (
                stdio_pool_policy
                if stdio_pool_policy is not None
                else self._mcp_stdio_pool_policy
            )
            if stdio_pool is None:
                self._retire_stdio_pool_if_stale_locked(transport_factory, next_policy)
            self._mcp_stdio_pool_policy = next_policy
            self._mcp_transport_factory = transport_factory
        self._mcp_sampling_completion = sampling_completion
        self._mcp_stdio_client_info = stdio_client_info
        if principal_scope is not None:
            self._mcp_principal_scope = principal_scope
        with self._subagent_configuration_lock:
            self._mcp_catalog = catalog
            self._subagent_configuration_stale = True

    def configure_connectors(
        self,
        catalog: ResolvedConnectorCatalog,
        selection: ResolvedConnectorSelection,
        gateway_factory: ConnectorGatewayFactory,
        *,
        gateway_authority_digest: str | None = None,
    ) -> None:
        # Each turn boundary resolves the subagents again; digesting a large
        # catalog every time would hold the event loop for tens of milliseconds.
        with self._subagent_configuration_lock:
            self._connector_configures_started += 1
            generation = self._connector_configures_started
            previous = self._connector_authority
        authority = (
            dataclass_replace(previous, gateway_factory=gateway_factory)
            if previous is not None
            and previous.serves(catalog, selection, gateway_authority_digest)
            else _ConnectorAuthority.of(
                catalog, selection, gateway_authority_digest, gateway_factory
            )
        )
        with self._subagent_configuration_lock:
            _require_comparable_subagent_connectors(
                self._configured_runtime_config,
                self._configured_adapter_config,
                catalog,
                selection,
                gateway_authority_digest,
            )
            if generation < self._connector_configure_committed:
                return
            self._connector_configure_committed = generation
            self._connector_authority = authority
            self._subagent_configuration_stale = True

    @property
    def connectors_configured(self) -> bool:
        """Whether a connector catalog has ever been applied to this Host.

        The first ``configure_connectors`` call installs the placeholder a
        deferred fresh start opens with. Embedders gate later placeholder
        writes on this flag, so one session's start cannot clobber the
        catalog another session's deferred resolve already installed.
        """
        return self._connector_authority is not None

    def _resolve_subagents(
        self,
        config: RustHarnessConfig,
        adapter: LocalRuntimeAdapterConfig,
        inputs: _SubagentInputs,
    ) -> ResolvedSubagentConfiguration:
        """The bindings and the root config they were resolved under.

        Returned as one value because they are only valid together: a config
        built from one ceiling will not open bindings resolved beneath another.
        """
        return resolve_subagent_configuration(
            with_child_result_wakes(config, adapter),
            adapter,
            materialization_root=self._storage_root / "capabilities",
            mcp_catalog=inputs.mcp_catalog,
            connector_catalog=inputs.connector_catalog,
            connector_selection=inputs.connector_selection,
            connector_gateway_authority_digest=inputs.connector_gateway_authority_digest,
            connector_policy_digest=inputs.connector_policy_digest,
            root_only_tools=inputs.root_only_tools,
        )

    def _subagent_inputs(self) -> _SubagentInputs:
        with self._subagent_configuration_lock:
            return self._subagent_inputs_locked()

    def _subagent_inputs_locked(self) -> _SubagentInputs:
        authority = self._connector_authority
        return _SubagentInputs(
            mcp_catalog=self._mcp_catalog,
            connector_catalog=authority.catalog if authority is not None else None,
            connector_selection=authority.selection if authority is not None else None,
            connector_gateway_authority_digest=(
                authority.gateway_authority_digest if authority is not None else None
            ),
            connector_policy_digest=(
                authority.policy_digest if authority is not None else None
            ),
            root_only_tools=_root_only_tool_routes(self._provided_tool_groups),
        )

    def _resolved_subagents(self) -> _SubagentSnapshot:
        with self._subagent_configuration_lock:
            if self._subagent_configuration_stale:
                self._resolve_subagent_configuration_locked()
                self._subagent_configuration_stale = False
            return _SubagentSnapshot(
                template=self._runtime_config_template_value,
                configuration=self._subagent_configuration_value,
                adapter=self._configured_adapter_config,
            )

    async def _to_worker[**P, R](
        self, function: Callable[P, R], *args: P.args, **kwargs: P.kwargs
    ) -> R:
        # Resolved on the loop first, so a worker seldom resolves while configure waits.
        self._resolved_subagents()
        return await asyncio.to_thread(function, *args, **kwargs)

    def _resolve_subagent_configuration_locked(self) -> None:
        config = self._configured_runtime_config
        adapter = self._configured_adapter_config
        if config is None:
            return
        if adapter is None or not _subagents_enabled(config):
            self._subagent_configuration_value = None
            self._runtime_config_template_value = config
            return
        resolved = self._resolve_subagents(
            config, adapter, self._subagent_inputs_locked()
        )
        self._subagent_configuration_value = resolved
        self._runtime_config_template_value = resolved.root_config

    @staticmethod
    def _resolve_local_config(
        cwd: str | Path | None, configured: LocalRuntimeAdapterConfig | None
    ) -> tuple[SessionWorkspace, LocalRuntimeAdapterConfig | None]:
        workspace = (
            configured.workspace if configured is not None else SessionWorkspace()
        )
        if cwd is not None:
            workspace = workspace.moved_to(cwd)
        local_config = (
            configured.with_workspace(workspace) if configured is not None else None
        )
        return workspace, local_config

    async def start(
        self,
        params: SessionStartParams,
        *,
        cwd: str | None = None,
        ephemeral: bool = False,
        initial_public_history: Sequence[JsonObject] = (),
        hook_bindings: Sequence[RustHarnessHookBinding] = (),
        hook_handlers: HookHandlers | None = None,
        plugin_lock: PluginLockV1 | None = None,
        started_by_session_id: str | None = None,
        session_id: str | None = None,
    ) -> UnifiedHarnessSessionBackend:
        """Start a new Session, under ``session_id`` when given.

        ``session_id`` must be a UUID in its lowercase hyphenated form. One
        whose Session folder exists (anything saved under it) is refused with
        ``HarnessSessionExistsError``, and one another open holds with
        ``HarnessSessionBusyError``.
        """
        started_at = time.perf_counter()
        self._guard_open()
        self._bind_loop()
        requested_id = session_id
        if requested_id is not None and not is_canonical_uuid(requested_id):
            raise ValueError(
                f"session ID must be a lowercase hyphenated UUID: {requested_id!r}"
            )
        session_id = requested_id or generate_session_id()

        def acquire_start_lease() -> SessionLease:
            lease = SessionLease(self._storage_root, session_id).acquire()
            if (
                requested_id is None
                or not self._store(session_id).session_root.exists()
            ):
                return lease
            lease.release()
            raise HarnessSessionExistsError(session_id)

        lease = await asyncio.to_thread(acquire_start_lease)
        session: UnifiedHarnessSessionBackend | None = None
        workspace, adapter_config = self._resolve_local_config(
            cwd, self._adapter_config()
        )
        metadata = SessionMetadataV1(
            cwd=str(workspace.cwd),
            root_session_id=session_id,
            started_by_session_id=started_by_session_id,
            hook_bindings=list(hook_bindings),
        )
        try:
            # Pin before either create path so an ephemeral session promotes with
            # the same plugin set as a durable session. A caller handing over a
            # lock (history/clear) restores it verbatim instead, exactly as a
            # fork does: the replacement continues a conversation whose tools
            # were already recorded, so what is installed now is irrelevant.
            plugins = (
                await self._restore_plugins(
                    session_id, plugin_lock, provider=self._plugin_provider
                )
                if plugin_lock is not None
                else await self._pin_plugins(session_id)
            )
            if ephemeral:
                subagents = self._resolved_subagents()
                session = await self._to_worker(
                    self._create_ephemeral,
                    session_id,
                    metadata,
                    lease,
                    plugins,
                    hook_handlers,
                    initial_public_history,
                    SessionConfig(core=subagents.template, local=adapter_config)
                    if adapter_config is not None
                    else None,
                    subagents=subagents,
                )
                generation = None
            else:
                session, stored = await self._to_worker(
                    self._create,
                    session_id,
                    metadata,
                    lease,
                    plugins,
                    hook_handlers,
                    adapter_config,
                )
                generation = stored.manifest.generation
            await self._initialize_integrations(session)
            if not session.ephemeral:
                await self._initialize_subagents(session, plugins)
        except BaseException as exc:
            record_session_operation(
                time.perf_counter() - started_at, operation="open", outcome="failure"
            )
            logger.warning(
                "Unified session open failed",
                extra={
                    "harness_backend": "unified",
                    "session_id": session_id,
                    "store_format": "mistral.vibe.unified-session-store/v1",
                    "failure_code": getattr(exc, "code", type(exc).__name__),
                },
                exc_info=exc,
            )
            if session is not None:
                await self._close_session(session)
            else:
                # The set is bound and no session owns it yet.
                await self._release_bound_plugins(session_id)
                await asyncio.to_thread(lease.release)
            raise
        attachment = await self._register(session)
        record_session_operation(
            time.perf_counter() - started_at, operation="open", outcome="success"
        )
        logger.info(
            "Unified session opened",
            extra={
                "harness_backend": "unified",
                "session_id": session_id,
                "store_format": "mistral.vibe.unified-session-store/v1",
                "generation": generation,
            },
        )
        return attachment

    async def resume(  # noqa: PLR0912, PLR0914, PLR0915 - one cohesive resume path
        self,
        session_id: str,
        *,
        history_limit: int,
        hook_bindings: Sequence[RustHarnessHookBinding] | None = None,
        hook_handlers: HookHandlers | None = None,
        owner: JsonValue = None,
        interrupt_left_turn: bool = False,
        interrupt_unrecoverable_left_turn: bool = False,
    ) -> UnifiedHarnessSessionBackend:
        """With `owner`, a root another owner stamped (see `stamp_owner`) opens
        without carrying on the turn a stopped process left in its tree: it is
        kept, untouched, until its owner opens the root or an interrupt ends it.
        Without, any left turn is carried on.

        With `interrupt_left_turn`, that turn, and any its subagents left
        running, end as interrupted instead, whoever opens the root: nothing is
        sent, run or asked again. `interrupt_unrecoverable_left_turn` does so
        only for a tree with a turn past its recovery cap, decided from the
        store it opens, or, for a root already open here, from the turn it
        holds for its owner; one it already carries on is left running.
        """
        interrupt = interrupt_left_turn
        ended_left_turn = False
        started_at = time.perf_counter()
        self._guard_open()
        self._bind_loop()
        requested_session_id = session_id
        resolved_unified_id = self._resolve_unified_session_id(session_id)
        legacy_reference = None
        if resolved_unified_id is None and self._legacy_source_resolver is not None:
            legacy_reference = self._legacy_source_resolver(session_id)
        legacy_session_id = (
            legacy_reference.session_id if legacy_reference is not None else session_id
        )
        session_id = (
            resolved_unified_id
            or self._resolve_legacy_import_id(legacy_session_id)
            or legacy_session_id
        )
        while True:
            if attachment := await self._attach_live_session(session_id):
                if not attachment.ephemeral and isinstance(
                    attachment._runtime_for_host().identity, SubagentSessionIdentity
                ):
                    await attachment.shutdown()
                    raise HarnessChildSessionRequiresParentError(session_id, "resumed")
                adapter_config = self._adapter_config()
                try:
                    if adapter_config is not None:
                        attachment.apply_adapter_config(
                            adapter_config.with_workspace(attachment.workspace)
                        )
                    if (
                        interrupt_unrecoverable_left_turn
                        and not interrupt
                        and attachment._holds_left_turn
                    ):
                        held = await asyncio.to_thread(
                            attachment._runtime_for_host().stored_session
                        )
                        interrupt = await asyncio.to_thread(
                            self._left_turn_exhausted, session_id, held
                        )
                    if interrupt:
                        attachment._ended_left_turn = (
                            await self._end_left_turn_at_resume(attachment)
                        )
                    else:
                        await self._carry_on_held_turn(attachment, owner)
                except BaseException:
                    await attachment.shutdown()
                    raise
                return attachment
            await self._wait_for_maintenance(session_id)
            store = self._read_store(session_id)
            load: _LoadingSession | None = None
            if store.exists:
                owns_load, load = await self._claim_session_load(session_id)
                if not owns_load:
                    loaded_session_id, error = await asyncio.shield(load.completed)
                    if error is not None:
                        raise error
                    session_id = loaded_session_id or session_id
                    continue
            try:
                lease = await self._acquire_session_lease(session_id)
            except BaseException as exc:
                if load is not None:
                    await self._finish_session_load(session_id, error=exc)
                raise
            try:
                if store.exists:
                    break
                imported_session_id = self._resolve_legacy_import_id(legacy_session_id)
            except BaseException as exc:
                await asyncio.to_thread(lease.release)
                if load is not None:
                    await self._finish_session_load(session_id, error=exc)
                raise
            if imported_session_id is None:
                break
            await asyncio.to_thread(lease.release)
            if load is not None:
                await self._finish_session_load(
                    session_id, loaded_session_id=imported_session_id
                )
            session_id = imported_session_id
        operation: Literal["restore", "import"] = "restore"
        source_backend: Literal["legacy", "unified"] = "unified"
        session: UnifiedHarnessSessionBackend | None = None
        try:
            if not store.exists:
                operation = "import"
                source_backend = "legacy"
                session, stored = await self._to_worker(
                    self._import_legacy,
                    session_id,
                    legacy_reference,
                    hook_bindings,
                    hook_handlers,
                )
                await asyncio.to_thread(lease.release)
                session_id = session.session_id
            else:
                stored = await asyncio.to_thread(store.load)
                if stored.is_log:
                    raise HarnessStoreRequiresNewerWriterError(session_id)
                if isinstance(stored.runtime_state.identity, SubagentSessionIdentity):
                    raise HarnessChildSessionRequiresParentError(session_id, "resumed")
                if isinstance(stored.runtime_state.lifecycle, DeletingSessionTree):
                    raise HarnessSessionDeleteError(
                        session_id, "Session tree deletion is incomplete"
                    )
                plugins = await self._restore_plugins(
                    session_id,
                    stored.runtime_state.plugin_lock,
                    provider=self._plugin_provider,
                )
                try:
                    proven = await self._to_worker(
                        self._preflight_restore, store, stored, plugins
                    )
                    try:
                        stored = proven.stored
                        if hook_bindings is not None:
                            stored = await asyncio.to_thread(
                                self._rebind_hook_bindings,
                                store,
                                stored,
                                list(hook_bindings),
                            )
                        session = await self._to_worker(
                            self._bind,
                            stored,
                            lease,
                            plugins,
                            hook_handlers,
                            cached_from=store,
                            # Rebound hooks change the configuration, so that
                            # generation is replayed under its own.
                            proven=proven if stored is proven.stored else None,
                        )
                    finally:
                        proven.discard()
                except BaseException:
                    await self._release_bound_plugins(session_id)
                    raise
                held_turn_id = await asyncio.to_thread(
                    self._turn_left_for_another_owner, session_id, stored, owner
                )
                if interrupt_unrecoverable_left_turn and not interrupt:
                    interrupt = await asyncio.to_thread(
                        self._left_turn_exhausted, session_id, stored
                    )
                if interrupt and _left_a_turn(stored):
                    held_turn_id = held_turn_id or "left"
                if held_turn_id is None:
                    await self._recover_opened(session, plugins)
                else:
                    session._hold_left_turn(
                        held_turn_id, partial(self._end_held_turn, session)
                    )
                    self._held_plugins[session_id] = plugins
                    if interrupt:
                        ended_left_turn = await self._end_left_turn_at_resume(session)
                stored = await asyncio.to_thread(
                    session._runtime_for_host().stored_session
                )
            if operation == "import":
                await self._initialize_integrations(session)
                await self._initialize_subagents(session)
        except BaseException as exc:
            failure_code = getattr(exc, "code", type(exc).__name__)
            add_recovery_failure(failure_code=failure_code, phase=operation)
            record_session_operation(
                time.perf_counter() - started_at,
                operation=operation,
                outcome="failure",
                source_backend=source_backend,
            )
            logger.warning(
                "Unified session restore failed",
                extra={
                    "harness_backend": "unified",
                    "session_id": session_id,
                    "requested_session_id": requested_session_id,
                    "store_format": "mistral.vibe.unified-session-store/v1",
                    "restore_phase": operation,
                    "source_backend": source_backend,
                    "import_outcome": "failure"
                    if operation == "import"
                    else "not_applicable",
                    "failure_code": failure_code,
                },
                exc_info=exc,
            )
            if session is not None:
                try:
                    await self._close_session(session)
                except BaseException as cleanup_error:
                    exc.add_note(
                        f"Unified session cleanup also failed with {type(cleanup_error).__name__}"
                    )
            await asyncio.to_thread(lease.release)
            if load is not None:
                await self._finish_session_load(session_id, error=exc)
            raise
        attachment = await self._register(session)
        attachment._ended_left_turn = ended_left_turn
        self._retire_read_stores((session_id,))
        if load is not None:
            await self._finish_session_load(session_id, loaded_session_id=session_id)
        record_session_operation(
            time.perf_counter() - started_at,
            operation=operation,
            outcome="success",
            source_backend=source_backend,
        )
        logger.info(
            "Unified session restored",
            extra={
                "harness_backend": "unified",
                "session_id": session_id,
                "requested_session_id": requested_session_id,
                "store_format": "mistral.vibe.unified-session-store/v1",
                "generation": stored.manifest.generation,
                "restore_phase": operation,
                "import_outcome": "success"
                if operation == "import"
                else "not_applicable",
            },
        )
        if operation == "restore":
            self._schedule_orphan_diagnostic(stored.runtime_state)
        return attachment

    async def _recover_opened(
        self,
        session: UnifiedHarnessSessionBackend,
        plugins: SessionPluginBinding | None,
    ) -> None:
        stored = await asyncio.to_thread(session._runtime_for_host().stored_session)
        root_left_turn = interrupted_turn_id(stored) is not None
        left_children = _running_child_turn_ids(stored)
        await self._initialize_subagents(session, plugins)
        # Ready the integration routes before recovery so a fresh MCP or
        # connector call in the continued turn can dispatch, but defer the
        # Core capability reconfigure: Core rejects reconfigure while the
        # in-flight turn is running.
        await self._initialize_integrations(session, push_to_core=False)
        if root_left_turn:
            # The continued turn can change the routes before it ends, so they
            # are pushed then, as they are at that point.
            await session.recover(
                once_idle=partial(self._push_integration_capabilities, session)
            )
        else:
            # The routes join the capability set the restore adopts, so the
            # resume publishes them and the configuration in one generation.
            self._defer_integration_capabilities(session, stored)
            await session.recover()
            # An idle root carries on only its subagents' turns: a stop of the
            # left turn then ends those.
            session._carried_on_children_only(left_children)

    def _defer_integration_capabilities(
        self, session: UnifiedHarnessSessionBackend, stored: StoredSession
    ) -> None:
        """Hand the restore the routes readied for ``session``, to adopt with
        the rest of its configuration once Core is idle.
        """
        mcp_runtime = session._mcp_runtime
        connector_runtime = session._connector_runtime
        if mcp_runtime is not None or connector_runtime is not None:
            session._runtime_for_host().defer_capability_update(
                _integration_capability_update(
                    self._capabilities_with_hooks(
                        stored.runtime_state.session_metadata.hook_bindings
                    ),
                    declared=session._client_tools,
                    mcp_snapshot=lambda: (
                        mcp_runtime.snapshot if mcp_runtime is not None else None
                    ),
                    connector_snapshot=lambda: (
                        connector_runtime.snapshot
                        if connector_runtime is not None
                        else None
                    ),
                )
            )

    def _turn_left_for_another_owner(
        self, session_id: str, stored: StoredSession, owner: JsonValue
    ) -> str | None:
        """The turn a stopped process left in this root's tree, when a stamped
        owner other than `owner` is to carry it on.
        """
        if owner is None:
            return None
        stamped = read_owner(self._session_root(session_id))
        if stamped is None or stamped == owner:
            return None
        return _left_turn_id(stored)

    async def _carry_on_held_turn(
        self, session: UnifiedHarnessSessionBackend, owner: JsonValue
    ) -> None:
        """Carry on the turn a root opened for another owner keeps, once its
        own owner opens it.
        """
        if not session._holds_left_turn:
            return
        session_id = session.session_id
        stamped = await asyncio.to_thread(read_owner, self._session_root(session_id))
        if owner is not None and stamped is not None and stamped != owner:
            return
        # A concurrent resume may have taken the turn, or a stop ended it,
        # meanwhile.
        async with session._left_turn_lock:
            held_turn_id = session._held_turn_id
            if held_turn_id is None:
                return
            plugins = self._held_plugins.pop(session_id, None)
            carried_on = session._carry_on_left_turn(
                self._recover_opened(session, plugins)
            )
        try:
            await carried_on
        except BaseException:
            # Nothing drives the turn: hold it again, so the next resume by its
            # owner retries the carry-on and a stop ends it.
            async with session._left_turn_lock:
                if not session._holds_left_turn:
                    session._hold_left_turn(
                        held_turn_id, partial(self._end_held_turn, session)
                    )
                    self._held_plugins[session_id] = plugins
            raise

    async def _end_left_turn_at_resume(
        self, session: UnifiedHarnessSessionBackend
    ) -> bool:
        """The one way a resume ends, as interrupted, what a stopped process
        left in a root's tree: the turn the root holds for its owner, the one
        its owner's resume already carried on, or, under an idle root, only
        its subagents' turns. Whether it ended any: False when a stop ended
        the held turn first. The resume reports it as ``ended_left_turn``.
        """
        session_id = session.session_id
        if session._holds_left_turn:
            return await self._end_held_turn(session)
        if await session._end_recovered_turn(_LEFT_TURN_INTERRUPTED):
            await self.interrupt_children(session_id, _LEFT_TURN_INTERRUPTED)
            return True
        if left := session._carried_on_child_turn_ids:
            await self.interrupt_children(
                session_id, _LEFT_TURN_INTERRUPTED, turn_ids=left
            )
            return True
        return False

    async def _end_held_turn(self, session: UnifiedHarnessSessionBackend) -> bool:
        """End the turn a root holds for its owner, and the turns its subagents
        left running, as interrupted: nothing is sent, run or asked again.
        False when another stop ended it, or its owner carried it on, first.
        """
        async with session._left_turn_lock:
            if not session._holds_left_turn:
                return False
            plugins = self._held_plugins.pop(session.session_id, None)
            await session._end_left_turn(_LEFT_TURN_INTERRUPTED)
            await self._initialize_subagents(
                session, plugins, end_left_turns=_LEFT_TURN_INTERRUPTED
            )
            await self._initialize_integrations(session)
            return True

    @_changes_stored_sessions(None)
    async def import_committed_history(self, source: ExternalCommittedHistory) -> str:
        """Persist an external completed history as a native Unified session.

        The session is intentionally left detached. Importing is a storage operation;
        opening the resulting session later follows the ordinary resume path.
        """
        self._guard_open()
        self._bind_loop()
        try:
            history = _INTEROP_HISTORY_ADAPTER.validate_python(source.history)
        except Exception as exc:
            raise ValueError("External committed history is invalid") from exc

        existing = await asyncio.to_thread(
            self._resolve_external_import_id, source.harness, source.session_id
        )
        if existing is not None:
            return existing

        target_session_id = generate_session_id()
        lease = await asyncio.to_thread(
            SessionLease(self._storage_root, target_session_id).acquire
        )
        try:
            metadata = SessionMetadataV1(
                cwd=source.cwd,
                root_session_id=target_session_id,
                external_import=ExternalImportMetadataV1(
                    harness=source.harness,
                    session_id=source.session_id,
                    source_cwd=source.source_cwd,
                ),
            )
            created_at = source.created_at or _now_milliseconds()
            state = _public_state(target_session_id, created_at, history, metadata)
            if source.title is not None:
                state = state.model_copy(
                    update={
                        "session": state.session.model_copy(
                            update={"title": source.title, "title_source": "manual"}
                        )
                    }
                )
            await self._to_worker(
                self._write_initial_store,
                target_session_id,
                history,
                None,
                metadata,
                created_at=created_at,
                public_state=state,
            )
        finally:
            await asyncio.to_thread(lease.release)
        logger.info(
            "Unified session imported",
            extra={
                "harness_backend": "unified",
                "session_id": target_session_id,
                "source_backend": source.harness,
                "source_session_id": source.session_id,
                "import_outcome": "success",
            },
        )
        return target_session_id

    async def continue_latest(
        self,
        *,
        history_limit: int,
        hook_bindings: Sequence[RustHarnessHookBinding] | None = None,
        hook_handlers: HookHandlers | None = None,
    ) -> UnifiedHarnessSessionBackend:
        self._guard_open()
        sessions = await self.list(limit=1)
        if sessions.continue_session_id is None:
            raise HarnessSessionNotFoundError("latest")
        return await self.resume(
            sessions.continue_session_id,
            history_limit=history_limit,
            hook_bindings=hook_bindings,
            hook_handlers=hook_handlers,
        )

    @_changes_stored_sessions("source_session_id")
    async def fork(  # noqa: PLR0914 - one cohesive fork path
        self,
        source_session_id: str,
        *,
        entry_id: str | None = None,
        include_entry: bool = True,
        history_limit: int,
        session_config: SessionConfig | None = None,
        hook_bindings: Sequence[RustHarnessHookBinding] | None = None,
        hook_handlers: HookHandlers | None = None,
        running_processes: Literal["keep", "refuse", "stop"] = "keep",
        turn_id: str | None = None,
        before_entry_id: str | None = None,
    ) -> HarnessSessionForkResult:
        """Copy a session into a new one, optionally cut at a user entry.

        With ``turn_id``, ``entry_id`` names the host-injected message that
        opened that Turn, as for ``rewind``.

        ``include_entry=False`` cuts the copy where ``rewind`` would: the anchor
        turn is dropped rather than kept, so the fork starts from the state the
        user was in before sending that message.

        ``running_processes`` says what happens to the source's running
        background processes: they keep running in the source, the fork is
        refused, or they are stopped first, as a ``rewind`` would.
        """
        self._guard_open()
        self._bind_loop()
        source_session_id = (
            self._resolve_unified_session_id(source_session_id) or source_session_id
        )
        source_session = self._live_session(source_session_id)
        source_snapshot: SessionForkSnapshot | None = None
        stopped_before_cut: list[ManagedProcessV1] = []
        if source_session is not None:
            session_config = _fork_live_session_config(
                source_session,
                session_config,
                self._resolved_subagents().template,
                self._adapter_config(),
            )
            unsaved = source_session._unsaved_fork_identity()
            if unsaved is not None:
                # Unused live sessions have an identity but no CURRENT pointer.
                # Copy the in-memory session instead of loading a store that does
                # not exist yet.
                metadata, plugin_lock = unsaved
                return await self._fork_unsaved_live_session(
                    source_session_id,
                    metadata=metadata,
                    plugin_lock=plugin_lock,
                    hook_bindings=hook_bindings,
                    hook_handlers=hook_handlers,
                    session_config=session_config,
                )
            runtime = source_session._runtime_for_host()
            if isinstance(runtime.identity, SubagentSessionIdentity):
                raise HarnessChildSessionRequiresParentError(
                    source_session_id, "forked"
                )
            stopped_before_cut = await _stop_or_refuse_before_fork(
                source_session,
                entry_id,
                include_entry=include_entry,
                running_processes=running_processes,
                turn_id=turn_id,
                before_entry_id=before_entry_id,
            )
            source_snapshot = await runtime.snapshot_for_fork(
                entry_id, include_entry=include_entry
            )
        temporary_lease: SessionLease | None = None
        try:
            if source_snapshot is None:
                temporary_lease = await self._acquire_session_lease(source_session_id)
                source = await asyncio.to_thread(self._fork_source, source_session_id)
                if isinstance(source.runtime_state.identity, SubagentSessionIdentity):
                    raise HarnessChildSessionRequiresParentError(
                        source_session_id, "forked"
                    )
                importable_history = self._importable_history(
                    source, "fork", besides_running_processes=source.is_log
                )
                source_snapshot = SessionForkSnapshot(
                    source=UnifiedInteropSourceV1(
                        session_id=source_session_id,
                        generation=source.manifest.generation,
                        snapshot_sequence=source.manifest.snapshot_sequence,
                    ),
                    history=tuple(
                        history_for_fork(
                            importable_history,
                            entry_id,
                            include_entry=include_entry,
                            public_entries=source.projection_state.snapshot.history.entries,
                            checkpoint=source.checkpoint,
                        )
                    ),
                    session_metadata=source.runtime_state.session_metadata.model_copy(
                        deep=True
                    ),
                    plugin_lock=source.runtime_state.plugin_lock.model_copy(deep=True),
                )
            history = list(source_snapshot.history)
            session_id = generate_fork_session_id(source_session_id)
            target_lease = await asyncio.to_thread(
                SessionLease(self._storage_root, session_id).acquire
            )
            provenance = ImportProvenanceV1(
                source=source_snapshot.source,
                history_sha256=history_fingerprint(history),
                imported_at=_timestamp(),
            )
            target_hook_bindings = (
                source_snapshot.session_metadata.hook_bindings
                if hook_bindings is None
                else list(hook_bindings)
            )
            target_metadata = SessionMetadataV1(
                cwd=(
                    source_snapshot.session_metadata.cwd
                    if session_config is None
                    else str(session_config.local.workspace.cwd)
                ),
                root_session_id=source_snapshot.session_metadata.root_session_id,
                parent_session_id=source_session_id,
                hook_bindings=target_hook_bindings,
            ).model_copy(update=source_snapshot.session_metadata.pin_values())
            # Verbatim: re-pinning would give the child a plugin environment
            # its inherited transcript was never recorded against.
            plugins = await self._restore_plugins(
                session_id, source_snapshot.plugin_lock, provider=self._plugin_provider
            )
            runtime_config = (
                None
                if session_config is None
                else self._runtime_config(
                    session_id,
                    target_hook_bindings,
                    plugins=plugins,
                    config=session_config.core,
                )
            )
            # The override's capabilities already carry the connector snapshot
            # merged in (see _runtime_config). The capability-update base must
            # stay connector-free: the acceptor re-adds the snapshot's groups on
            # top of it, so a connector-bearing base double-registers a tool
            # group and Core rejects the reconfigure. This is the pre-merge base
            # _runtime_config composed from, with the fork's hook bindings.
            capability_base = (
                None
                if session_config is None
                else self._capabilities_with_hooks(
                    target_hook_bindings, config=session_config.core
                )
            )
            try:
                stored = await self._to_worker(
                    self._write_initial_store,
                    session_id,
                    history,
                    provenance,
                    target_metadata,
                    config=runtime_config,
                    plugins=plugins,
                )
                session = await self._to_worker(
                    self._bind,
                    stored,
                    target_lease,
                    plugins,
                    hook_handlers,
                    runtime_config_override=runtime_config,
                    capability_base=capability_base,
                    adapter_config_override=(
                        None if session_config is None else session_config.local
                    ),
                )
                await self._initialize_integrations(session)
                await self._initialize_subagents(session, plugins)
            except BaseException:
                await self._release_bound_plugins(session_id)
                await asyncio.to_thread(target_lease.release)
                raise
            attachment = await self._register(session)
            await session._runtime_for_host().announce_rewind_stops(stopped_before_cut)
            return HarnessSessionForkResult(
                source_session_id=source_session_id, session=attachment
            )
        finally:
            if temporary_lease is not None:
                await asyncio.to_thread(temporary_lease.release)

    @_changes_stored_sessions(None)
    async def rewind(
        self,
        session_id: str,
        entry_id: str,
        *,
        turn_id: str | None = None,
        before_entry_id: str | None = None,
        running_processes: Literal["refuse", "stop"] = "refuse",
    ) -> UnifiedHarnessSessionBackend:
        """Cut the session back to before the user entry ``entry_id``, in place.

        ``entry_id`` names a user message by its client message id. With
        ``turn_id``, it names the host-injected message that opened that Turn:
        such a Turn has no user entry, so its own entries start it, or, when it
        published none, the public entry ``before_entry_id`` that followed it.

        A rewind replaces the context the session's background processes are
        tracked in, so running ones either refuse the rewind or are stopped
        first. The model is told about each stopped process whose start the
        rewound history keeps. A turn reserved while the cut is building
        refuses the rewind as a conflict, as a summary does.
        """
        session, runtime = await self._quiescent_root_session(session_id, "rewound")
        if turn_id is None:
            _refuse_a_rewind_that_landed(runtime.projection, entry_id)
        _refuse_a_turn_on_its_way(session, runtime, operation="rewind")
        async with session.turn_start_boundary():
            _refuse_a_turn_on_its_way(session, runtime, operation="rewind")
            if turn_id is None:
                _refuse_a_rewind_that_landed(runtime.projection, entry_id)
            stopped = await _stop_or_refuse_running_processes(
                session,
                "rewind",
                entry_id,
                stop=running_processes == "stop",
                turn_id=turn_id,
                before_entry_id=before_entry_id,
            )
            await self._cut_at_user_entry(
                session,
                runtime,
                entry_id,
                None,
                stopped=stopped,
                turn_id=turn_id,
                before_entry_id=before_entry_id,
            )
        return session

    async def check_summarizable(
        self,
        session_id: str,
        entry_id: str,
        *,
        scope: SummaryScope,
        running_processes: Literal["refuse", "stop"] = "refuse",
    ) -> SummaryCheck:
        """Refuse a summary of the Session around the user entry ``entry_id`` early.

        Run before the summary is written, so a summary that ``summarize``
        would refuse costs no model call: a turn on its way refuses it as a
        conflict (``HarnessSummaryConflictError``). Running background
        processes refuse it unless ``running_processes`` is ``"stop"``; the
        check itself stops none, ``summarize`` does. Returns the public
        history's last entry, which ``summarize`` expects to find unchanged,
        and the model context the summary replaces that the public history
        does not show.

        A process left running here can end on its own while the summary is
        written, and its notification can wake a turn: ``summarize`` then
        refuses the summary as written from another conversation
        (``HarnessSummaryConflictError``), and the caller retries after
        paying for one summary in vain. This is rare and leaves the Session
        whole.
        """
        session, runtime = await self._quiescent_root_session(session_id, "summarized")
        _refuse_a_turn_on_its_way(session, runtime)
        if running_processes == "stop" and _running_processes(runtime.runtime_state):
            # The store folds nothing while a process runs: read the Core.
            _refuse_what_stopping_would_not_lift(runtime, "summarize", entry_id)
            checkpoint = await runtime.committed_checkpoint()
            history = history_from_checkpoint(checkpoint)
        else:
            await _stop_or_refuse_running_processes(
                session, "summarize", entry_id, stop=False
            )
            stored = await runtime.fold_idle_journal()
            history = self._importable_history(stored, "summarize")
            checkpoint = stored.checkpoint
        anchor = self._user_anchor(history, entry_id, runtime.projection)
        messages = checkpoint_messages(checkpoint)
        _refuse_empty_summary(messages, anchor, scope)
        replaced = messages[anchor:] if scope == "from_here" else messages[:anchor]
        return SummaryCheck(
            last_entry_id=_last_entry_id(runtime.projection),
            model_context=tuple(_unpublished_context(replaced)),
        )

    @_changes_stored_sessions(None)
    async def summarize(
        self,
        session_id: str,
        entry_id: str,
        *,
        scope: SummaryScope,
        summary: str,
        message: str,
        expected_last_entry_id: str | None,
        running_processes: Literal["refuse", "stop"] = "refuse",
    ) -> UnifiedHarnessSessionBackend:
        """Replace part of the conversation with a summary written by the caller.

        ``from_here`` replaces the user entry ``entry_id`` and everything after
        it, keeping the conversation before it; the public history ends with a
        ``summary`` checkpoint, unless a child result the replacement carries
        (see below) adds its own entry after it. ``up_to_here`` replaces
        everything before the entry's turn, keeping the entry and what
        follows; the public history starts with the checkpoint. ``summary``
        is the text the checkpoint shows, ``message`` the user message the
        model reads in place of the replaced part. Files are left as they
        are.

        The summary was written from the conversation ``check_summarizable``
        saw: a pending turn, a turn being started, input that would start
        one, or a public history whose last entry is no longer
        ``expected_last_entry_id``, refuses it rather than cut a conversation
        the summary does not describe.

        A summary replaces the context the session's background processes are
        tracked in, so running ones either refuse it or, with
        ``running_processes`` ``"stop"``, are stopped right before the cut;
        the model is told about each, as after a rewind. Notifications still
        waiting for the next turn are delivered again to the new context,
        starting no turn of their own; a process ending during the summary
        still wakes an idle agent once the summary is done. The returned
        session's projection already holds a carried child result's public
        entry, so the response this method's caller sends back carries it
        too; no later read is needed to see it.
        """
        self._guard_open()
        live = self._live_session(
            self._resolve_unified_session_id(session_id) or session_id
        )
        if live is not None and live._has_pending_turns():
            raise HarnessSummaryConflictError()
        session, runtime = await self._quiescent_root_session(session_id, "summarized")
        # Stopping cannot be undone: nothing stops for a summary the cut would
        # refuse as written from another conversation, nor while a Turn is on
        # its way. A Turn start may wait for this summary's caller: refuse it,
        # not wait for it.
        _refuse_a_turn_on_its_way(session, runtime)
        if _last_entry_id(runtime.projection) != expected_last_entry_id:
            raise HarnessSummaryConflictError()
        # No Turn starts from here to the cut, while the processes stop.
        async with session.turn_start_boundary():
            # One may have come on its way while the boundary waited for the
            # lifecycle lock.
            _refuse_a_turn_on_its_way(session, runtime)
            stopped = await _stop_or_refuse_running_processes(
                session, "summarize", entry_id, stop=running_processes == "stop"
            )
            await self._cut_at_user_entry(
                session,
                runtime,
                entry_id,
                _Summary(
                    details=SummaryCheckpointDetails(
                        entry_id=entry_id, summary=summary, scope=scope
                    ),
                    message=message,
                    expected_last_entry_id=expected_last_entry_id,
                ),
                stopped=stopped,
            )
        return session

    async def _quiescent_root_session(
        self, session_id: str, operation: str
    ) -> tuple[UnifiedHarnessSessionBackend, DurableSessionRuntime]:
        self._guard_open()
        session_id = self._resolve_unified_session_id(session_id) or session_id
        session = self._live_session(session_id)
        if session is None:
            raise HarnessSessionNotFoundError(session_id)
        await session._wait_for_pending_turns()
        runtime = session._runtime_for_host()
        if isinstance(runtime.identity, SubagentSessionIdentity):
            raise HarnessChildSessionRequiresParentError(session_id, operation)
        return session, runtime

    @staticmethod
    def _user_anchor(
        history: list[InteropHistoryMessageV1],
        entry_id: str,
        public: PublicSessionState,
        *,
        injected: bool = False,
    ) -> int:
        """The index in ``history`` of the user message ``entry_id``.

        ``injected`` when ``entry_id`` names a host-injected message, which is
        always in ``history``.
        """
        try:
            return history_user_anchor(history, entry_id)
        except ValueError:
            if injected:
                raise
            # A message no model call read (a pre_agent hook skipped its Turn, or
            # the Turn ended before the hook passed it on) is only in the public
            # history, which this reads whole only then.
            discarded = discarded_user_anchor(
                history, entry_id, materialized_history(public.history.entries)
            )
            if discarded is None:
                raise
            return discarded

    async def _cut_at_user_entry(
        self,
        session: UnifiedHarnessSessionBackend,
        runtime: DurableSessionRuntime,
        entry_id: str,
        summary: _Summary | None,
        *,
        stopped: Sequence[ManagedProcessV1] = (),
        turn_id: str | None = None,
        before_entry_id: str | None = None,
    ) -> None:
        """Drop the user entry ``entry_id`` and everything after it, or summarize.

        Without a ``summary`` this is a rewind. With one, the summary stands
        for the part its scope names, and the Session keeps the other part. A
        conversation that changed since the summary was written is refused
        rather than cut unsummarized. The model is told about the ``stopped``
        processes, and those an earlier rewind stopped without it hearing of
        it yet, whose start the session keeps.

        With ``turn_id``, ``entry_id`` names the host-injected message that
        opened that Turn, as for ``rewind``: the cut lands before the Turn's
        whole Core group, and in the public history at the Turn's first entry
        or ``before_entry_id``.
        """
        session_id = session.session_id
        operation: Literal["rewind", "summarize"] = (
            "rewind" if summary is None else "summarize"
        )
        stored = await runtime.fold_idle_journal()
        history = self._importable_history(stored, operation)
        public = runtime.projection.model_copy(deep=True)
        # A cut falls anywhere in the public history: it reads it whole.
        public_entries = materialized_history(public.history.entries)
        if (
            summary is not None
            and _last_entry_id(public) != summary.expected_last_entry_id
        ):
            raise HarnessSummaryConflictError()
        anchor = self._user_anchor(
            history, entry_id, public, injected=turn_id is not None
        )
        messages = checkpoint_messages(stored.checkpoint)
        if summary is not None:
            _refuse_empty_summary(messages, anchor, summary.details.scope)
        public_anchor = (
            next(
                (
                    index
                    for index, entry in enumerate(public_entries)
                    if entry.get("id") == entry_id
                ),
                None,
            )
            if turn_id is None
            else injected_turn_public_anchor(
                history, anchor, public_entries, turn_id, before_entry_id
            )
        )
        if turn_id is not None:
            anchor = injected_turn_start(stored.checkpoint, history, anchor)
        if public_anchor is None:
            if turn_id is not None:
                raise ValueError(
                    f"Cannot place the start of host-injected turn {turn_id} "
                    "in public history"
                )
            raise ValueError(f"Cannot {operation} from unknown user entry: {entry_id}")
        now = _now_milliseconds()
        # Notifications still waiting for a Turn go with the replaced context:
        # announce them again. A rewind keeps only the starts before its cut;
        # a summary still stands for the part it replaces.
        pending = _unique_processes([*stopped, *runtime.rewind_stops_awaiting_model()])
        announced = (
            pending
            if summary is not None
            else processes_started_before(
                pending,
                public_entries,
                turn_public_start(public_entries, public_anchor),
            )
        )
        kept = _kept_by_cut(
            public_entries,
            public_anchor,
            messages,
            history,
            anchor,
            _CutMark(session_id=session_id, entry_id=entry_id, now=now),
            summary,
        )
        projection = public.model_copy(
            update={
                "session": public.session.model_copy(
                    update={"updated_at": now}
                    | (
                        {}
                        if kept.keeps_latest_turn
                        else {"status": IdleSessionStatus()}
                    )
                ),
                "history": public.history.model_copy(update={"entries": kept.entries}),
                "latest_turn": public.latest_turn if kept.keeps_latest_turn else None,
            }
        )
        checkpoint = await session._run_off_loop(
            _cut_checkpoint,
            session_id,
            kept.messages,
            kept.history,
            runtime.config,
            self._attachments_root(session_id),
            name=f"cut-checkpoint-{session_id}",
        )
        _refuse_what_arrived_during_the_cut(session, runtime, operation)
        with _refused_if_closed_meanwhile(session, operation):
            try:
                # Core's input still waiting for a Turn goes with the replaced
                # context: a summary carries its notifications over.
                await runtime.replace_quiescent_context(
                    checkpoint=checkpoint,
                    projection=projection,
                    carry=None
                    if summary is None
                    else partial(_pending_notifications, announced=pending),
                )
            except ContextReplacementRefusedError as refused:
                raise _cut_conflict(operation) from refused
            await finish_despite_cancellation(
                _settle_landed_cut(session, runtime, announced),
                name=f"cut-settle-{session_id}",
            )

    async def _fork_unsaved_live_session(
        self,
        source_session_id: str,
        *,
        metadata: SessionMetadataV1,
        plugin_lock: PluginLockV1,
        hook_bindings: Sequence[RustHarnessHookBinding] | None,
        hook_handlers: HookHandlers | None,
        session_config: SessionConfig | None,
    ) -> HarnessSessionForkResult:
        session_id = generate_fork_session_id(source_session_id)
        target_lease = await asyncio.to_thread(
            SessionLease(self._storage_root, session_id).acquire
        )
        target_metadata = SessionMetadataV1(
            cwd=(
                metadata.cwd
                if session_config is None
                else str(session_config.local.workspace.cwd)
            ),
            root_session_id=metadata.root_session_id,
            parent_session_id=source_session_id,
            hook_bindings=(
                metadata.hook_bindings if hook_bindings is None else list(hook_bindings)
            ),
        ).model_copy(update=metadata.pin_values())
        plugins = await self._restore_plugins(
            session_id, plugin_lock, provider=self._plugin_provider
        )
        try:
            session = await self._to_worker(
                self._create_ephemeral,
                session_id,
                target_metadata,
                target_lease,
                plugins,
                hook_handlers,
                session_config=session_config,
            )
            await self._initialize_integrations(session)
        except BaseException:
            await self._release_bound_plugins(session_id)
            await asyncio.to_thread(target_lease.release)
            raise
        attachment = await self._register(session)
        return HarnessSessionForkResult(
            source_session_id=source_session_id, session=attachment
        )

    async def rewrite_session_plugins(
        self, session_id: str, requested: Sequence[ResolvedPluginDefinition]
    ) -> SessionPluginBinding:
        """Re-pin a live, idle session onto a new plugin request.

        The `config/write` half of pinning, in three ordered steps: the session
        refuses a re-pin it cannot accept, then ingest, checkout and bind run
        against the new request, then a set that survived all three is written
        into a new generation. Refusing first matters because preparing binds
        the new set live — a rejection afterwards would leave the session
        running plugins its lock does not name. What the guard cannot cover is
        a turn that starts while the new set is being built; the apply half
        rejects that too, and the previous lock is re-bound before it raises.

        Through the session's own provider, the one that releases the set and
        that the session's adapter reads it from; the Host's is whichever
        session configured it last.
        """
        self._guard_open()
        session = self._live_session(session_id)
        if session is None:
            raise HarnessSessionNotFoundError(session_id)
        provider = session._bound_plugin_provider
        if provider is None:
            if not requested:
                return empty_plugin_binding()
            raise PluginRestoreError([
                PluginRestoreDiagnostic(
                    code=PluginRestoreDiagnosticCode.LOCK_INVALID,
                    plugin_name=definition.name,
                    content_digest=definition.content_digest,
                    message="the config requests plugins but the session has no plugin provider",
                )
                for definition in requested
            ])
        binder = SessionPluginBinder(provider, self._resolved_plugin_store())
        previous_lock = await session._guard_plugin_rewrite()
        hook_bindings = session._hook_bindings()
        plugins = await binder.create(requested, session_id=session_id)
        try:
            await session._rewrite_plugins(
                plugins=plugins,
                # The rebuilt Core keeps the session's hooks: a re-pin swaps
                # plugins, not the hooks the session was started with.
                config=self._runtime_config(session_id, hook_bindings, plugins=plugins),
                subagents=self._reloaded_subagents(session, plugins),
            )
        except BaseException:
            # The new set is already live and the old lock is still recorded;
            # releasing would leave the session plugin-less, so put back what
            # the lock names instead.
            await self._rebind_recorded_plugins(
                session_id, previous_lock, provider=provider
            )
            raise
        return plugins

    async def list(  # noqa: PLR0913 - every filter of the public listing
        self,
        *,
        limit: int,
        cursor: str | None = None,
        cwd: str | None = None,
        root_session_id: str | None = None,
        parent_session_id: str | None = None,
        session_ids: Sequence[str] | None = None,
        interrupted: bool = False,
        owner: JsonValue = None,
        unheld_owned: bool = False,
        resuming_owner: JsonValue = None,
        resuming_session_ids: Collection[str] | None = None,
    ) -> HarnessSessionListResult:
        """With `session_ids`, only those sessions are read, so the cost
        follows the ids asked for rather than every stored session.

        With `unheld_owned`, only the roots stamped with exactly `owner` that
        no process holds open.

        With `interrupted`, only the roots a process that stopped or died left
        with a turn running in their tree (a subagent maps to its root), held by
        no process, whose recovery was not already started too often, and
        stamped with exactly `owner` (see `stamp_owner`). A root never stamped
        is never listed. Otherwise `owner` leaves out the trees another owner
        stamped.
        """
        self._guard_open()
        return await asyncio.to_thread(
            self._list,
            limit,
            cursor,
            cwd,
            root_session_id,
            parent_session_id,
            self._ephemeral_session_ids(),
            self._live_listings(),
            session_ids,
            interrupted,
            owner,
            unheld_owned=unheld_owned,
            resuming_owner=resuming_owner,
            resuming_session_ids=resuming_session_ids,
        )

    async def stamp_owner(
        self, root_session_id: str, owner: JsonValue, *, only_unstamped: bool = False
    ) -> bool:
        """Record the client that opened this root Session, replacing any other.

        Only that owner is then offered a turn a stopped process leaves running
        in the Session's tree; a None owner, a client with no account, leaves
        it to no one. A Session not stored yet is stamped when its first turn
        stores it. Best effort: a failed write is logged.

        ``only_unstamped``: stamp a stored Session no owner ever stamped, such
        as one stored before owners were recorded, and leave any other alone.

        Returns whether ``owner`` owns the Session afterwards.
        """
        if owner is None:
            if not only_unstamped:
                await self._stamp(root_session_id, None)
            return False
        session_root = self._session_root(root_session_id)
        if only_unstamped and await asyncio.to_thread(
            _is_stamped_or_unstored, session_root
        ):
            return await asyncio.to_thread(read_owner, session_root) == owner
        await self._stamp(root_session_id, owner)
        return True

    async def _stamp(self, root_session_id: str, owner: JsonValue) -> None:
        session_root = self._session_root(root_session_id)
        self._owners[root_session_id] = owner
        if await asyncio.to_thread((session_root / "CURRENT").is_file):
            await asyncio.to_thread(write_owner, session_root, owner)

    async def read(
        self,
        params: SessionReadParams,
        *,
        resuming_owner: JsonValue = None,
        resuming_session_ids: Collection[str] | None = None,
    ) -> HarnessSessionReadResult:
        if session := self._live_session(params.session_id):
            result = await session.read(params)
            return HarnessSessionReadResult(
                snapshot=result.snapshot,
                cwd=session.cwd,
                started_by_session_id=session.started_by_session_id,
            )
        # Off the loop: the holder's cache lock is held while it folds a write.
        held = await asyncio.to_thread(
            self._session_catalog().open_session_generation, params.session_id
        )
        if held is not None:
            # Open on another Host of this process, which holds its lease.
            metadata = held.session.runtime_state.session_metadata
            return HarnessSessionReadResult(
                snapshot=_snapshot(held.session.projection_state, params.history_limit),
                cwd=metadata.cwd,
                started_by_session_id=metadata.started_by_session_id,
                child_records=await asyncio.to_thread(
                    known_child_records,
                    held.session.runtime_state.subagents,
                    ClosedSubagentLog(self._session_root(params.session_id)),
                ),
            )
        store = self._read_store(params.session_id)
        if not store.exists:
            self._retire_read_stores((params.session_id,))
            raise HarnessSessionNotFoundError(params.session_id)
        retirements = self._read_stores.retirements
        tail = await asyncio.to_thread(store.read_projection_tail, params.history_limit)
        # A session without a stored preview derives it from its first message,
        # which only the whole history holds.
        if tail is not None and (
            tail.projection_state.snapshot.session.preview or tail.before is None
        ):
            projection = tail.projection_state
            metadata = tail.session_metadata
            is_log = tail.is_log
            subagents = tail.subagents
        else:
            try:
                stored = await asyncio.to_thread(store.load)
            except HarnessInvalidSessionStoreError:
                if not await asyncio.to_thread(lambda: store.exists):
                    self._retire_read_stores((params.session_id,))
                    raise HarnessSessionNotFoundError(params.session_id) from None
                raise
            projection = stored.projection_state
            metadata = stored.runtime_state.session_metadata
            is_log = stored.is_log
            subagents = stored.runtime_state.subagents
        # From the history returned, not a separate read of the pointer.
        read_only_reason: ReadOnlyReason | None = (
            STORE_REQUIRES_NEWER_WRITER if is_log else None
        )
        self._admit_read_store(store, since=retirements)
        # No live runtime here, and if no process holds the lease the session is
        # not executing anywhere: preserve as running only while its left turn
        # is being carried on, else settle its stalled projection.
        snapshot = projection.snapshot
        if not await asyncio.to_thread(
            session_is_live, self._storage_root, params.session_id
        ):
            if read_only_reason is None and await asyncio.to_thread(
                self._is_resuming_left_turn,
                params.session_id,
                metadata.root_session_id or params.session_id,
                metadata.parent_session_id,
                snapshot,
                resuming_owner,
                resuming_session_ids,
            ):
                snapshot = preserve_resuming_projection(snapshot)
            else:
                snapshot = settle_stalled_projection(
                    snapshot, observed_at=_now_milliseconds()
                )
        projection = projection.model_copy(update={"snapshot": snapshot})
        return HarnessSessionReadResult(
            snapshot=_snapshot(projection, params.history_limit),
            cwd=metadata.cwd,
            started_by_session_id=metadata.started_by_session_id,
            read_only_reason=read_only_reason,
            child_records=await asyncio.to_thread(
                known_child_records,
                subagents,
                ClosedSubagentLog(self._session_root(params.session_id)),
            ),
        )

    def _is_resuming_left_turn(
        self,
        session_id: str,
        root_session_id: str,
        parent_session_id: str | None,
        snapshot: PublicSessionState,
        resuming_owner: JsonValue,
        resuming_session_ids: Collection[str] | None,
    ) -> bool:
        status = snapshot.session.status
        if not isinstance(status, RunningSessionStatus | BlockedSessionStatus):
            return False
        latest_turn = snapshot.latest_turn
        if latest_turn is None or latest_turn.status != "in_progress":
            return False
        if resuming_session_ids is not None:
            if (
                session_id not in resuming_session_ids
                and root_session_id not in resuming_session_ids
            ):
                return False
        elif resuming_owner is None or not _offers_left_turns(
            resuming_owner, read_owner(self._session_root(root_session_id))
        ):
            return False
        if parent_session_id is not None and not self._runs_child(
            parent_session_id, session_id
        ):
            return False
        return not recovery_exhausted(self._session_root(session_id), latest_turn.id)

    @_changes_stored_sessions(None)
    async def relocate(
        self,
        session_id: str,
        *,
        config: SessionConfig,
        checkpoint: JsonObject,
        history_limit: int,
        hook_bindings: Sequence[RustHarnessHookBinding] = (),
        hook_handlers: HookHandlers | None = None,
    ) -> HarnessSessionReadResult:
        """Relocate a live or detached root Session without resuming it."""
        self._guard_open()
        resolved = self._resolve_unified_session_id(session_id) or session_id
        if session := self._live_session(resolved):
            if session._is_subagent:
                raise HarnessChildSessionRequiresParentError(resolved, "relocated")
            return await self._relocate_live_session(
                session,
                config,
                checkpoint,
                history_limit=history_limit,
                hook_bindings=hook_bindings,
                hook_handlers=hook_handlers,
            )

        store = self._store(resolved)
        if not store.exists:
            raise HarnessSessionNotFoundError(session_id)
        lease = await asyncio.to_thread(
            SessionLease(self._storage_root, resolved).acquire
        )
        try:
            stored = await asyncio.to_thread(store.load)
            if isinstance(stored.runtime_state.identity, SubagentSessionIdentity):
                raise HarnessChildSessionRequiresParentError(resolved, "relocated")
            if not stored.runtime_state.quiescent:
                raise HarnessSessionBusyError(resolved)
            cwd = str(config.local.workspace.cwd)
            stored_metadata = stored.runtime_state.session_metadata
            if stored_metadata.cwd == cwd:
                return HarnessSessionReadResult(
                    snapshot=_snapshot(stored.projection_state, history_limit),
                    cwd=cwd,
                    started_by_session_id=stored_metadata.started_by_session_id,
                )
            plugins, _, binder = await self._prepare_relocation_plugins(resolved)
            try:
                # The relocation record has no field for Session API facts. The
                # checkpoint gets its position when the Session next opens,
                # numbered in history order, as the last entry.
                projector = SessionProjector(stored.projection_state, NO_FACTS)
                update = projector.append_public_history_entries(
                    [checkpoint], observed_at=_now_milliseconds()
                )
                delta = compute_projection_delta(
                    stored.projection_state.snapshot, update.journaled_snapshot
                )
                metadata = stored_metadata.relocated_to(cwd).model_copy(
                    update={"hook_bindings": list(hook_bindings)}
                )
                record = await asyncio.to_thread(
                    store.relocate_session,
                    metadata,
                    plugins.lock,
                    update.projection.watermark,
                    delta,
                )
                projection = update.projection.model_copy(
                    update={"snapshot_sequence": record.sequence}
                )
                return HarnessSessionReadResult(
                    snapshot=_snapshot(projection, history_limit),
                    cwd=metadata.cwd,
                    started_by_session_id=metadata.started_by_session_id,
                )
            finally:
                if binder is not None:
                    await binder.release(session_id=resolved)
        finally:
            await asyncio.to_thread(lease.release)

    async def _relocate_live_session(
        self,
        session: UnifiedHarnessSessionBackend,
        config: SessionConfig,
        checkpoint: JsonObject,
        *,
        history_limit: int,
        hook_bindings: Sequence[RustHarnessHookBinding],
        hook_handlers: HookHandlers | None,
    ) -> HarnessSessionReadResult:
        previous_lock = await session._guard_relocation()
        if config.local.workspace == session.workspace:
            snapshot = await session.read(
                SessionReadParams(
                    session_id=session.session_id, history_limit=history_limit
                )
            )
            return HarnessSessionReadResult(
                snapshot=snapshot.snapshot,
                cwd=session.cwd,
                started_by_session_id=session.started_by_session_id,
            )

        previous_provider = session._bound_plugin_provider
        plugins, provider, binder = await self._prepare_relocation_plugins(
            session.session_id
        )
        relocated_config = SessionConfig(
            core=self._runtime_config(
                session.session_id, hook_bindings, plugins=plugins
            ),
            local=config.local,
        )
        foreign_handlers = hook_handlers or session.foreign_hook_handlers
        handlers = merge_hook_handlers(self._hook_handlers, foreign_handlers)
        try:
            snapshot = await session.relocate(
                relocated_config,
                checkpoint,
                history_limit=history_limit,
                plugins=plugins,
                plugin_provider=provider,
                release_plugins=(
                    partial(binder.release, session_id=session.session_id)
                    if binder is not None
                    else None
                ),
                read_plugin_info=(
                    partial(binder.info, session_id=session.session_id)
                    if binder is not None
                    else None
                ),
                unpromoted_core=self._resolved_subagents().template,
                hook_bindings=hook_bindings,
                hook_handlers=handlers,
                foreign_hook_handlers=foreign_handlers,
            )
        except BaseException:
            await self._rollback_relocation_plugins(
                session.session_id,
                binder=binder,
                provider=provider,
                previous_provider=previous_provider,
                previous_lock=previous_lock,
            )
            raise
        return HarnessSessionReadResult(
            snapshot=snapshot,
            cwd=session.cwd,
            started_by_session_id=session.started_by_session_id,
        )

    async def adopt_plugin_provider(
        self, session_id: str, provider: SessionPluginProvider
    ) -> None:
        """Move a session not promoted yet onto ``provider``.

        For a caller that rebuilt the session's context in place, provider
        included, such as a start that moves into another checkout before its
        first turn. The session's subagents project their agent types and model
        routes through its own provider, so one left on the provider it opened
        with keeps reading the configuration that provider was built from. Its
        first turn, reserved already or not, promotes with the set bound here.
        A promoted session is refused: its Core configuration and subagents
        were built from the previous provider's set. The caller passes the
        provider rather than this reading the Host's: another session
        configuring the Host in between would win otherwise.

        The previous provider releases the set before ``provider`` binds it:
        both stage the session's files in the same place, so a release after
        the bind would delete what the new bind staged. When the new bind or
        the swap fails, the previous provider binds the lock again and the
        error propagates.

        Runs inside the session's turn-start boundary, which every promotion
        waits out: a first turn promoting between the release and the swap
        would run on the released set. A cancelled caller waits for the swap
        to finish: once the previous set is released, only the new bind or the
        rollback leaves the session a bound set. The boundary does not cover a
        plugin re-pin: the caller serializes the adoption with those, as Vibe's
        adapter does under its plugin reload lock.
        """
        self._guard_open()
        session = self._live_session(session_id)
        if session is None:
            raise HarnessSessionNotFoundError(session_id)
        async with session.turn_start_boundary():
            if self._live_session(session_id) is not session:
                raise HarnessSessionNotFoundError(session_id)
            previous = session._bound_plugin_provider
            if provider is previous:
                return
            await _finish_through_cancel(
                asyncio.create_task(
                    self._swap_plugin_provider(session, previous, provider)
                ),
                "Plugin provider adoption failed after its caller was cancelled",
            )

    def bound_plugin_provider(self, session_id: str) -> SessionPluginProvider | None:
        """The provider whose set the live Session owns, if it is live."""
        session = self._live_session(session_id)
        return None if session is None else session._bound_plugin_provider

    async def _swap_plugin_provider(
        self,
        session: UnifiedHarnessSessionBackend,
        previous: SessionPluginProvider | None,
        provider: SessionPluginProvider,
    ) -> None:
        session_id = session.session_id
        lock = session._unpromoted_plugin_lock()
        store = self._resolved_plugin_store()
        owned = SessionPluginBinder(provider, store)
        # Every release here, the ones a failed bind runs included, runs to its
        # end: one still running would delete the files the next bind stages in
        # the same place. Vibe's provider only drops its in-memory state and
        # those files, so the wait is short.
        binder = SessionPluginBinder(provider, store, bounded_release=False)
        if previous is not None:
            await SessionPluginBinder(previous, store, bounded_release=False).release(
                session_id=session_id
            )
        try:
            plugins = await binder.restore(lock, session_id=session_id)
            await session._adopt_unpromoted_plugins(
                plugins,
                provider,
                partial(owned.release, session_id=session_id),
                partial(owned.info, session_id=session_id),
            )
        except BaseException:
            # A bind that fails releases itself, but a provider may only end
            # the bind in flight there, as Vibe's does; this drops the set.
            await binder.release(session_id=session_id)
            if previous is not None:
                await self._rebind_recorded_plugins(
                    session_id, lock, provider=previous, bounded_release=False
                )
            raise

    async def _prepare_relocation_plugins(
        self, session_id: str
    ) -> tuple[
        SessionPluginBinding, SessionPluginProvider | None, SessionPluginBinder | None
    ]:
        provider = self._plugin_provider
        if provider is None:
            return empty_plugin_binding(), None, None
        binder = SessionPluginBinder(provider, self._resolved_plugin_store())
        plugins = await binder.create(self._requested_plugins, session_id=session_id)
        return plugins, provider, binder

    async def _rollback_relocation_plugins(
        self,
        session_id: str,
        *,
        binder: SessionPluginBinder | None,
        provider: SessionPluginProvider | None,
        previous_provider: SessionPluginProvider | None,
        previous_lock: PluginLockV1,
    ) -> None:
        if binder is None:
            return
        if provider is not previous_provider:
            # Do not release the new binding: binder.release deletes the
            # session's .runtime directory, which the session still uses at
            # its original location. The old binding is intact in the
            # previous provider; the new binding's MCP connections are
            # orphaned and will be reaped.
            return
        try:
            await binder.restore(previous_lock, session_id=session_id)
        except Exception:
            logger.warning(
                "Plugin relocation rollback failed; the session may not match its recorded plugin lock",
                extra={
                    "harness_backend": "unified",
                    "session_id": session_id,
                    "plugin_count": len(previous_lock.plugins),
                },
                exc_info=True,
            )

    @property
    def _read_stores(self) -> SharedReadStores:
        return self._catalog_cache.read_stores

    def _read_store(self, session_id: str) -> UnifiedSessionStore:
        store = self._read_stores.get(session_id)
        if store is not None and store.root == self._storage_root:
            return store
        return self._store(session_id)

    def _admit_read_store(
        self, store: UnifiedSessionStore, *, since: int | None = None
    ) -> None:
        if self._closed or self._live_session(store.session_id) is not None:
            return
        self._read_stores.admit(self._read_store_owner, store, since=since)

    def _retire_read_stores(self, session_ids: Iterable[str]) -> None:
        self._read_stores.retire(session_ids)

    @_changes_stored_sessions("session_id")
    async def rename(
        self, session_id: str, title: str, *, source: TitleSource = "manual"
    ) -> SessionSnapshot:
        """Set a Session's title, live or stored.

        ``source`` records who chose the title: ``manual`` for the user, ``auto``
        for an automatic title writer.
        """
        self._guard_open()
        normalized = title.strip()
        if not normalized:
            raise ValueError("Session title cannot be empty.")
        if session := self._live_session(session_id):
            return await session.rename(normalized, source=source)

        store = self._store(session_id)
        if not store.exists:
            raise HarnessSessionNotFoundError(session_id)
        lease = await asyncio.to_thread(
            SessionLease(self._storage_root, session_id).acquire
        )
        try:
            stored = await asyncio.to_thread(store.load)
            observed_at = _now_milliseconds()
            prior = stored.projection_state.snapshot
            state = renamed_session_state(
                prior, normalized, observed_at=observed_at, source=source
            )
            # Offline rename bypasses SessionProjector, so it builds its own
            # delta (a single envelope change, entries untouched) to keep the
            # journal on the delta path.
            await asyncio.to_thread(
                store.advance_projection_delta,
                stored.projection_state.watermark + 1,
                compute_projection_delta(prior, state),
            )
            # The title is journalled; folding it keeps the next open from
            # replaying a journal for a session nobody is running.
            try:
                await asyncio.to_thread(store.fold_journal)
            except Exception:
                logger.warning(
                    "Could not fold the journal of a renamed session",
                    extra={"session_id": session_id},
                    exc_info=True,
                )
            refreshed = await asyncio.to_thread(store.load)
            return _snapshot(refreshed.projection_state, 0)
        finally:
            await asyncio.to_thread(lease.release)

    def references_child(self, root_session_id: str, child_session_id: str) -> bool:
        return any(
            child.child_session_id == child_session_id
            for child in self._known_child_records(root_session_id)
        )

    def _known_child_records(
        self, root_session_id: str
    ) -> tuple[ChildSessionRecord, ...]:
        root = self._live_session(root_session_id)
        if root is None or root.ephemeral:
            return ()
        controller = self._subagent_controller(root_session_id)
        if controller is not None:
            return controller.known_child_records()
        runtime = root._runtime_for_host()
        subagents = runtime.runtime_state.subagents
        if subagents is None:
            return ()
        return known_child_records(subagents, ClosedSubagentLog(runtime.session_root))

    def live_child(
        self, root_session_id: str, child_session_id: str
    ) -> UnifiedHarnessSessionBackend | None:
        """The open Session of one of the root's subagents, or None."""
        if not self.references_child(root_session_id, child_session_id):
            return None
        return self._live_session(child_session_id)

    async def read_child_background_process_output(
        self,
        root_session_id: str,
        child_session_id: str,
        request: BackgroundProcessOutputRead,
    ) -> BackgroundProcessOutputResult:
        """A page of a process's output, of one of the root's subagents.

        A loaded subagent answers itself. One that is not, after a resume or an
        eviction, runs nothing, so its processes' output is read from its store,
        as a root's finished process is.
        """
        for _ in range(_LIVE_CHILD_ATTEMPTS):
            live = self._child_process_owner(root_session_id, child_session_id)
            if live is None:
                return await self._read_stored_process_output(child_session_id, request)
            try:
                return await live.read_background_process_output(request)
            except HarnessNotImplementedError:
                # It closed after the lookup: read it from its store instead.
                continue
        return await self._read_stored_process_output(child_session_id, request)

    async def stop_child_background_process(
        self, root_session_id: str, child_session_id: str, process_id: str
    ) -> BackgroundProcessStopResult:
        """Stop a process of one of the root's subagents.

        A subagent that is not loaded runs nothing: it answers its stored
        status, as a root does for a process already finished.
        """
        for _ in range(_LIVE_CHILD_ATTEMPTS):
            live = self._child_process_owner(root_session_id, child_session_id)
            if live is None:
                break
            try:
                return await live.stop_background_process(process_id)
            except HarnessNotImplementedError:
                continue
        # As for output, a subagent that opened meanwhile answers itself.
        async with self._child_lock:
            live = await self._settled_child(child_session_id)
            if live is None:
                async with self._stored_child_process(
                    child_session_id, process_id
                ) as process:
                    return BackgroundProcessStopResult(
                        process_id=process.process_id,
                        status=process.status,
                        exit_code=process.exit_code,
                    )
        return await live.stop_background_process(process_id)

    def _child_process_owner(
        self, root_session_id: str, child_session_id: str
    ) -> UnifiedHarnessSessionBackend | None:
        """The loaded Session of a subagent the root references, or None."""
        self._guard_open()
        if not self.references_child(root_session_id, child_session_id):
            raise HarnessSessionNotFoundError(child_session_id)
        return self._live_session(child_session_id)

    async def _read_stored_process_output(
        self, session_id: str, request: BackgroundProcessOutputRead
    ) -> BackgroundProcessOutputResult:
        # The child lock keeps the subagent from opening while its store is
        # read. One that opened first answers itself, outside the lock, since a
        # page of a running process can wait for output.
        async with self._child_lock:
            live = await self._settled_child(session_id)
            if live is None:
                async with self._stored_child_process(session_id, request.process_id):
                    return await read_finished_process_output(
                        UnifiedSessionStore(
                            self._storage_root, session_id
                        ).session_root,
                        request,
                    )
        return await live.read_background_process_output(request)

    async def _settled_child(
        self, session_id: str
    ) -> UnifiedHarnessSessionBackend | None:
        """The loaded Session of a subagent, or None once it is closed.

        Call with the child lock held. A subagent being evicted or closed still
        holds its lease: wait until it lets go, rather than find its store busy.
        """
        while (entry := self._sessions.get(session_id)) is not None:
            if entry.state == "open":
                return entry.session
            await entry.closed.wait()
        return None

    @asynccontextmanager
    async def _stored_child_process(
        self, session_id: str, process_id: str
    ) -> AsyncIterator[ManagedProcessV1]:
        """A process of a subagent that is not loaded, held under its lease.

        Call with the child lock held. The store is read through the read cache,
        so polling a finished process does not load the session each time. A
        process stored as running outlived the Runtime that ran it: it is
        reconciled as orphaned, as the output cleanup does, since no one can
        report on it any more.
        """
        store = self._read_store(session_id)
        if not store.exists:
            raise HarnessSessionNotFoundError(session_id)
        lease = await self._acquire_session_lease(session_id)
        try:
            retirements = self._read_stores.retirements
            process = _stored_process(await asyncio.to_thread(store.load), process_id)
            self._admit_read_store(store, since=retirements)
            if process.status == "running":
                self._retire_read_stores((session_id,))
                process = await asyncio.to_thread(
                    _orphan_stored_processes, self._storage_root, session_id, process_id
                )
            yield process
        finally:
            await asyncio.to_thread(lease.release)

    def child_session_records(
        self, root_session_id: str
    ) -> tuple[ChildSessionRecord, ...]:
        """Copies of the root's persisted child records: its state's, in stored
        order, then the closed ones retired from it.

        A resumed root carries records for children that are not bound yet;
        callers use them to enumerate children without forcing each one to load.
        The copies are read-only views: mutating harness state requires the
        runtime's own commit path.
        """
        return tuple(
            record.model_copy(deep=True)
            for record in self._known_child_records(root_session_id)
        )

    def session_model_facts(self, session_id: str) -> RustModelFacts | None:
        """The model facts a live session's Core runs with, or None.

        A subagent can run on another model than its root, with its own context
        window and compaction threshold. One that is not loaded reports those of
        the binding it opens under. None for a session that is not open or has
        not been promoted yet.
        """
        session = self._live_session(session_id)
        runtime = session._runtime if session is not None else None
        if runtime is not None:
            return runtime.config.settings.context.model_facts
        for entry in tuple(self._sessions.values()):
            controller = self._subagent_controller(entry.session.session_id)
            binding = (
                None if controller is None else controller.child_binding(session_id)
            )
            if isinstance(binding, LocalChildSessionBinding):
                return binding.core_config.settings.context.model_facts
        return None

    async def wait_for_children_settled(self, root_session_id: str) -> None:
        """Wait until none of a live root's children has a Turn running.

        Each child is then idle, failed or closed. Waiting starts no root Turn:
        a child's late result stays queued for the root. Returns at once for a
        root without subagents, or one that is not live.
        """
        controller = self._subagent_controller(root_session_id)
        if controller is not None:
            await controller.wait_until_settled()

    async def interrupt_children(
        self,
        root_session_id: str,
        reason: str,
        *,
        turn_ids: frozenset[str] | None = None,
    ) -> tuple[ChildInterruptResult, ...]:
        """Interrupt every running child of a live root, the way the root's own
        ``interrupt`` call would, with ``reason`` as the child Turn's reason.
        Returns one result per child that was running: an interrupt that
        fails for one child is reported for it and does not stop the others.

        Does not wait for the children to settle; see
        :meth:`wait_for_children_settled`. With ``turn_ids``, only the children
        running those Turns are interrupted.
        """
        controller = self._subagent_controller(root_session_id)
        if controller is None:
            return ()
        return await controller.interrupt_running_children(reason, turn_ids=turn_ids)

    def request_in_force(self, session_id: str) -> RequestInForce | None:
        """What smart approve judges a live session's calls against now."""
        session = self._live_session(session_id)
        return None if session is None else session.request_in_force()

    async def message_idle_child(
        self,
        root_session_id: str,
        child_session_id: str,
        message: str,
        *,
        content_meta: JsonObject | None = None,
    ) -> ChildMessageResult:
        """Start a new Turn of an idle child of a live root with ``message``,
        the way the root's own ``send_message`` call would, without steering.

        A child running a Turn, or waiting on the root's concurrent Turn
        limit, is reported ``busy`` and left as it is. The child's result
        reaches the root as a notification, like any other child result.
        ``content_meta`` is set on the message's content block, so the child's
        public history carries it as it does for a host's own Turn.
        """
        controller = self._subagent_controller(root_session_id)
        if controller is None:
            return ChildMessageResult(
                outcome="unavailable", error="Session has no live subagents"
            )
        return await controller.message_idle_child(
            child_session_id, message, content_meta=content_meta
        )

    def _subagent_controller(self, root_session_id: str) -> SubagentController | None:
        root = self._live_session(root_session_id)
        runtime = root._runtime if root is not None else None
        return runtime._subagent_controller if runtime is not None else None

    def open_callbacks(self, root_session_id: str) -> tuple[JsonObject, ...]:
        callbacks: list[JsonObject] = []
        for entry in self._open_entries():
            session = entry.session
            if session.session_id == root_session_id:
                callbacks.extend(session.open_callbacks())
                continue
            if session.ephemeral:
                continue
            identity = session._runtime_for_host().identity
            if (
                isinstance(identity, SubagentSessionIdentity)
                and identity.parent_session_id == root_session_id
            ):
                callbacks.extend(session.open_callbacks())
        return tuple(callbacks)

    async def respond_to_callback(self, root_session_id: str, params: object) -> object:
        session_id = getattr(params, "session_id", None)
        if not isinstance(session_id, str):
            raise TypeError("callback result requires a session_id")
        session = self._live_session(session_id)
        if session is None:
            raise HarnessSessionNotFoundError(session_id)
        if session_id != root_session_id:
            if session.ephemeral:
                raise HarnessSessionNotFoundError(session_id)
            identity = session._runtime_for_host().identity
            if not (
                isinstance(identity, SubagentSessionIdentity)
                and identity.parent_session_id == root_session_id
            ):
                raise HarnessSessionNotFoundError(session_id)
        return await session.respond_to_callback(params)

    async def session_cwd(self, session_id: str) -> str | None:
        """Best-effort stored cwd of a session, resolved without resuming it.

        A session runs in the cwd it was created with (the Core uses ``metadata.cwd``
        for tools and bash), so its hooks must be discovered and compiled against that
        same cwd -- not the caller's invocation cwd. The delivery adapter needs the
        stored cwd before it builds the resume/continue/fork context, so it calls this
        first. Returns None for an unknown session; the caller then falls back to the
        request cwd.
        """
        self._guard_open()
        resolved = self._resolve_unified_session_id(session_id) or session_id
        if session := self._live_session(resolved):
            return session.cwd
        entry = await self._catalog_entry(resolved)
        if entry is not None:
            return entry.metadata.cwd
        if self._legacy_source_resolver is not None:
            reference = self._legacy_source_resolver(session_id)
            if reference is not None:
                return reference.cwd or None
        return None

    async def session_pin(self, session_id: str, pin: SessionPin) -> str | None:
        """Best-effort value stored for a session pin (see ``SessionPin``)."""
        return (await self.session_pins(session_id))[pin]

    async def session_pins(self, session_id: str) -> dict[SessionPin, str | None]:
        self._guard_open()
        resolved = self._resolve_unified_session_id(session_id) or session_id
        if session := self._live_session(resolved):
            return {pin: session.pin(pin) for pin in SessionPin}
        entry = await self._catalog_entry(resolved)
        if entry is not None:
            return {pin: entry.metadata.pin(pin) for pin in SessionPin}
        if self._legacy_source_loader is not None:
            source = self._legacy_source_loader(session_id)
            if source.state == "quiescent":
                return {pin: source.pin(pin) for pin in SessionPin}
        return dict.fromkeys(SessionPin)

    async def create_or_restore_child(
        self,
        *,
        identity: SubagentSessionIdentity,
        binding: ResolvedChildSessionBinding,
        spawn_key: str,
        start_new_actions: bool,
        require_existing: bool,
        instructions: str | None = None,
    ) -> ChildSessionHandle:
        """Bind one parent-owned child while retaining its exclusive store lease.

        ``instructions``, a generic child's own, replace its binding's.
        """
        self._guard_open(ChildHostClosedError)
        core_config, adapter_config = child_config(binding, identity.session_id)
        if instructions is not None:
            core_config = core_config.model_copy(
                update={"system_instructions": instructions}
            )
        if not isinstance(binding, LocalChildSessionBinding):
            raise TypeError("local child Host requires a local child binding")
        core_config, hook_handlers = self._inherit_parent_hooks(identity, core_config)
        async with self._child_lock:
            live = self._live_session(identity.session_id)
            if live is not None:
                _validate_child_runtime_state(
                    live._runtime_for_host().runtime_state,
                    identity=identity,
                    binding=binding,
                    spawn_key=spawn_key,
                )
                await live._restore_child_execution(start_new_actions=start_new_actions)
                return ChildSessionHandle(session_id=identity.session_id)

            lease = await self._acquire_session_lease(identity.session_id)
            session: UnifiedHarnessSessionBackend | None = None
            plugins = empty_plugin_binding()
            try:
                # A rebind or read just before may have loaded it; the bound
                # Session holds it from here on.
                store = self._read_store(identity.session_id)
                self._retire_read_stores((identity.session_id,))
                if store.exists:
                    stored = await asyncio.to_thread(store.load)
                    _validate_child_runtime_state(
                        stored.runtime_state,
                        identity=identity,
                        binding=binding,
                        spawn_key=spawn_key,
                    )
                    plugins = await self._restore_plugins(
                        identity.session_id,
                        stored.runtime_state.plugin_lock,
                        provider=self._plugin_provider,
                    )
                    core_config = core_config.model_copy(
                        update={"plugins": list(plugins.definitions)}, deep=True
                    )
                    restored_core = await asyncio.to_thread(
                        stored.restore_core, core_config
                    )
                    restored_core.close()
                else:
                    if require_existing:
                        raise RuntimeError(
                            f"durable child Session store is missing: {identity.session_id}"
                        )
                    if binding.integrations_enabled:
                        parent = self._live_session(identity.parent_session_id)
                        if parent is None:
                            raise HarnessSessionNotFoundError(
                                identity.parent_session_id
                            )
                        plugins = await self._restore_plugins(
                            identity.session_id,
                            parent._runtime_for_host().runtime_state.plugin_lock,
                            provider=self._plugin_provider,
                        )
                        core_config = core_config.model_copy(
                            update={"plugins": list(plugins.definitions)}, deep=True
                        )
                    metadata = SessionMetadataV1(
                        cwd=str(adapter_config.workspace.cwd),
                        root_session_id=identity.root_session_id,
                        parent_session_id=identity.parent_session_id,
                        subagent_spawn_key=spawn_key,
                        subagent_template_digest=binding.template_digest,
                        subagent_policy_ceiling_digest=binding.policy_ceiling_digest,
                        hook_bindings=list(core_config.capabilities.hook_bindings),
                    )
                    stored = await self._to_worker(
                        self._write_initial_store,
                        identity.session_id,
                        [],
                        None,
                        metadata,
                        config=core_config,
                        identity=identity,
                        plugins=plugins,
                    )
                session = await self._to_worker(
                    self._bind,
                    stored,
                    lease,
                    plugins,
                    hook_handlers,
                    runtime_config_override=core_config,
                    adapter_config_override=adapter_config,
                    integrations_enabled=binding.integrations_enabled,
                    cached_from=store,
                    inherited_client_tools=(
                        self._declared_client_tools(identity.parent_session_id)
                        if binding.inherits_tool_groups
                        else None
                    )
                    or (),
                    inherits_client_tools=binding.inherits_tool_groups,
                )
                if binding.integrations_enabled:
                    # Ready the routes so a continued turn can dispatch them, but
                    # leave Core alone: settling the child adopts the binding's own
                    # capability set wholesale, and that set is the base the routes
                    # compose onto, so a push that goes first is rolled straight
                    # back off. Publish once the settle leaves Core on that base,
                    # the way resume does for a root.
                    await self._initialize_integrations(
                        session, push_to_core=False, mcp_from_cache=False
                    )
                await self._register(session)
                # A read that finished while it opened may have cached it again;
                # live, it admits no more.
                self._retire_read_stores((identity.session_id,))
                await session._restore_child_execution(
                    start_new_actions=start_new_actions,
                    once_idle=(
                        partial(self._push_integration_capabilities, session)
                        if binding.integrations_enabled
                        else None
                    ),
                )
            except BaseException:
                if session is not None:
                    await self._close_session(session)
                else:
                    await self._release_bound_plugins(identity.session_id)
                    await asyncio.to_thread(lease.release)
                raise
            return ChildSessionHandle(session_id=identity.session_id)

    def _inherit_parent_hooks(
        self, identity: SubagentSessionIdentity, core_config: RustHarnessConfig
    ) -> tuple[RustHarnessConfig, HookHandlers]:
        """The child's Core config with every hook its parent runs, and their handlers.

        A child binding is resolved beneath the Host's configuration, which holds no
        session hooks: those are bound to each root when it starts or resumes. The
        child therefore takes them from its parent, both the bindings its Core
        dispatches and the handlers behind them. Missing either half fails open, since
        Core asks for no hook it has no binding for and an unresolvable binding is
        skipped rather than fatal, so a guard would stop guarding the moment the model
        delegates. A parent that cannot be found is an error for the same reason.
        """
        parent = self._live_session(
            identity.parent_session_id
        ) or self._opening_parents.get(identity.parent_session_id)
        if parent is None:
            raise HarnessSessionNotFoundError(identity.parent_session_id)
        own = core_config.capabilities.hook_bindings
        known = {binding.id for binding in own}
        inherited = [
            binding
            for binding in parent._runtime_for_host().config.capabilities.hook_bindings
            if binding.id not in known
        ]
        if inherited:
            core_config = core_config.model_copy(
                update={
                    "capabilities": core_config.capabilities.model_copy(
                        update={"hook_bindings": [*own, *inherited]}, deep=True
                    )
                },
                deep=True,
            )
        return core_config, parent.foreign_hook_handlers

    async def start_child_turn(
        self,
        child: ChildSessionHandle,
        *,
        message: str,
        target: SpawnTarget,
        operation_key: str,
    ) -> ChildCommandAdmission:
        session = self._require_live_child(child)
        identity = session._runtime_for_host().identity
        if not isinstance(identity, SubagentSessionIdentity):
            raise ValueError("parent command targeted a non-subagent Session")
        await session._start_parent_turn(
            parent_session_id=identity.parent_session_id,
            message=message,
            target=target,
            operation_key=operation_key,
        )
        return ChildCommandAdmission(target=target, turn_id=target.command.turn_id)

    async def send_child_message(
        self,
        child: ChildSessionHandle,
        *,
        message: str,
        known_generation: ChildGenerationRef,
        operation_key: str,
        content_meta: JsonObject | None = None,
    ) -> ChildCommandAdmission:
        session = self._require_live_child(child)
        identity = session._runtime_for_host().identity
        if not isinstance(identity, SubagentSessionIdentity):
            raise ValueError("parent command targeted a non-subagent Session")
        target = await session._send_parent_message(
            parent_session_id=identity.parent_session_id,
            message=message,
            known_generation=known_generation,
            operation_key=operation_key,
            content_meta=content_meta,
        )
        return ChildCommandAdmission(target=target, turn_id=target.command.turn_id)

    async def wait_until_child_takes_messages(self, child_session_id: str) -> None:
        """Wait until a loaded child is recovered and past its pre_agent hooks."""
        session = self._live_session(child_session_id)
        if session is not None:
            await session._wait_until_takes_messages()

    async def child_runs_pre_agent_hooks(self, child_session_id: str) -> bool:
        session = self._live_session(child_session_id)
        return session is not None and await session._runs_pre_agent_hooks()

    async def interrupt_child(
        self,
        child: ChildSessionHandle,
        *,
        target: InterruptTarget | CloseRunningTarget,
        operation_key: str,
        reason: str = "interrupted by parent",
    ) -> ChildCommandAdmission:
        session = self._require_live_child(child)
        identity = session._runtime_for_host().identity
        if not isinstance(identity, SubagentSessionIdentity):
            raise ValueError("parent command targeted a non-subagent Session")
        await session._interrupt_parent_turn(
            parent_session_id=identity.parent_session_id,
            target=target,
            operation_key=operation_key,
            reason=reason,
        )
        return ChildCommandAdmission(target=target, turn_id=target.command.turn_id)

    async def wait_for_child_generation(
        self, child: ChildSessionHandle, generation: int, timeout_ms: int
    ) -> ChildTurnOutcome:
        session = self._require_live_child(child)
        turn_id = f"{child.session_id}:turn:{generation}"
        state = session._state_for_host()
        phase = session._parent_turn_phase(state, turn_id)
        if phase == "gone":
            raise RuntimeError("child Session does not retain the requested generation")
        if phase == "running":
            if timeout_ms <= 0:
                raise TimeoutError
            state = await asyncio.wait_for(
                session._wait_for_parent_turn(turn_id), timeout=timeout_ms / 1000
            )
        return _child_turn_outcome(state, generation, turn_id)

    async def acknowledge_child_command(
        self, child: ChildSessionHandle, *, operation_key: str
    ) -> None:
        await self._require_live_child(child)._acknowledge_parent_command(operation_key)

    async def child_command_admission(
        self, child_session_id: str, *, operation_key: str
    ) -> ChildCommandAdmission | None:
        session = self._live_session(child_session_id)
        state = (
            session._runtime_for_host().runtime_state
            if session is not None
            else await asyncio.to_thread(
                lambda: self._store(child_session_id).load().runtime_state
            )
            if self._store(child_session_id).exists
            else None
        )
        if state is None:
            return None
        receipt = state.parent_command_receipts.get(operation_key)
        if receipt is None:
            return None
        return ChildCommandAdmission(
            target=receipt.target, turn_id=receipt.result.turn_id
        )

    async def unload_child(self, child: ChildSessionHandle) -> None:
        async with self._child_lock:
            session = self._live_session(child.session_id)
            if session is not None:
                await self._close_session(session)

    async def delete_child(self, child_session_id: str) -> None:
        async with self._child_lock:
            session = self._live_session(child_session_id)
            if session is not None:
                await self._close_session(session)
            lease = await asyncio.to_thread(
                SessionLease(self._storage_root, child_session_id).acquire
            )
            try:
                await asyncio.to_thread(self._store(child_session_id).delete)
            finally:
                await asyncio.to_thread(lease.release)

    @_changes_stored_sessions("child")
    async def reconfigure_child(
        self, child: ChildSessionHandle, binding: ResolvedChildSessionBinding
    ) -> bool:
        """Push a binding's live adapter config into a child session.

        For a live child, applies the adapter config and updates the child
        session's stored metadata digests so ``_validate_child_runtime_state``
        accepts the child on its next interaction.

        For a non-live child (evicted from memory), journals the new metadata
        digests in its store so the child remains consistent with the new
        binding on restore.

        Returns ``True`` if the child was updated, ``False`` if it could not
        be found (neither live nor in storage).
        """
        from mistralai_vibe_local_harness.vibe._subagents._configuration import (
            child_config,
        )

        session = self._live_session(child.session_id)
        if session is not None:
            _, adapter_config = child_config(binding, child.session_id)
            await session.adopt_child_binding(adapter_config, binding)
            return True
        store = self._read_store(child.session_id)
        retirements = self._read_stores.retirements
        if not store.exists:
            return False
        metadata_update: dict[str, object] = {
            "subagent_template_digest": binding.template_digest,
            "subagent_policy_ceiling_digest": binding.policy_ceiling_digest,
        }
        if isinstance(binding, LocalChildSessionBinding):
            metadata_update["cwd"] = str(binding.adapter_config.workspace.cwd)
        # A parent rebinds its children each time it adopts their bindings,
        # mostly to what they already hold: the catalogue answers that
        # without loading the child's store (and may record what it read in
        # its document). Nothing is written then, so no lease is needed; a
        # change still takes the lease below.
        listed = await asyncio.to_thread(
            self._session_catalog().entry, child.session_id, store
        )
        if (
            listed is not None
            and listed.metadata.model_copy(update=metadata_update) == listed.metadata
        ):
            if store.last_load_bytes:
                self._admit_read_store(store, since=retirements)
            return True
        lease = await self._acquire_session_lease(child.session_id)
        # Written through a store holding the lease, so the summary follows;
        # it then serves later reads, its cache checked on disk again.
        leased = self._leased_store(child.session_id, lease)

        def adopt_and_load() -> StoredSession:
            leased.adopt_cached_generation(store)
            return leased.load()

        try:
            current = (await asyncio.to_thread(adopt_and_load)).runtime_state
            metadata = current.session_metadata.model_copy(update=metadata_update)
            if metadata != current.session_metadata:
                await asyncio.to_thread(leased.update_session_metadata, metadata)
        finally:
            await asyncio.to_thread(lease.release)
        if leased.last_load_bytes:
            self._admit_read_store(leased, since=retirements)
        return True

    async def child_turn_in_flight(self, child_session_id: str) -> bool:
        """Whether a child's own store holds a Turn that has not settled.

        Background processes do not count: a child that left a process
        running is idle and can take a message.
        """
        session = self._live_session(child_session_id)
        if session is not None:
            runtime = session._runtime_for_host()
            return runtime.inspection.status in {"running", "compacting"} or any(
                receipt.state == "reserved"
                for receipt in runtime.runtime_state.command_receipts
            )
        store = self._store(child_session_id)
        if not store.exists:
            return False
        # Only the Turn counts here: reservations of an unloaded child settle
        # when it loads, and one that resumes a Turn then is met by the send.
        stored = await asyncio.to_thread(store.load)
        turn = stored.projection_state.snapshot.latest_turn
        return turn is not None and turn.status == "in_progress"

    async def reconfigure_subagents(
        self, session_id: str, adapter_config: LocalRuntimeAdapterConfig
    ) -> None:
        """Refresh the subagent configuration and propagate to children.

        Called when the parent's adapter config changes mid-session (e.g. an
        agent mode switch) so the subagent bindings pick up the new
        ``bypass_approval`` and ``tool_modes``, and already-running children
        are reconfigured too.

        Scoped to the calling session: only that session's controller is
        rebound, and the host-global ``_configured_adapter_config`` is not
        overwritten. The bindings and ceiling are still resolved from the
        host-global catalogs, so with several root sessions open the
        host-level catalog configured last applies to every session rebound
        through this path, not each session's own.
        """
        entry = self._sessions.get(session_id)
        if entry is None:
            return
        # An unpromoted session has no subagents yet; promotion resolves them
        # from the session's latest adapter config.
        runtime = entry.session._runtime
        if runtime is None:
            return
        controller = runtime._subagent_controller
        if controller is None:
            return
        # Resolve subagent bindings from the calling session's adapter config,
        # not the host-global one, so other sessions are unaffected.
        base = self._subagents_for_session(adapter_config)
        if base is None:
            return
        # Restored even when the lock pins no package: the provider still
        # projects the workspace's agent types and rejections. Through the
        # session's own provider: the Host's is whichever session configured
        # it last, whose model routes would send this session's children to
        # the wrong provider. A Session opened without one does not fall back
        # to the Host's either: it rebinds with no plugins, or fails when its
        # lock pins some, rather than silently dropping them.
        plugins = await self._restore_plugins(
            session_id,
            runtime.runtime_state.plugin_lock,
            provider=entry.session._bound_plugin_provider,
        )
        resolved = _extend_subagent_bindings(base, adapter_config, plugins)
        if resolved is None:
            return
        await controller.reconfigure_agent_types(
            resolved.bindings,
            resolved.policy_ceiling,
            rejected_agent_types=resolved.rejected_agent_types,
        )
        self._subagent_pins[controller] = (base, adapter_config)

    async def reconfigure_live_subagents(self) -> None:
        """Re-resolve subagent bindings from the current host catalogs.

        Called when a host-level catalog is (re)configured after sessions were
        already opened, e.g. when a deferred connector resolve completes, so
        every live session controller's policy ceiling and agent-type bindings
        are rebuilt from the new catalogs instead of the placeholders captured
        at open time. Each session is rebound under its own adapter config;
        sessions without a subagent controller are skipped. The catalogs are
        host-global, so with several root sessions open every session's
        ceiling is rebuilt from the catalog configured last, not from each
        session's own.
        """
        subagents = self._resolved_subagents()
        if subagents.configuration is None:
            return
        for entry in list(self._sessions.values()):
            adapter = entry.session.adapter_config
            if adapter is None:
                adapter = subagents.adapter
            if adapter is None:
                continue
            # Through the session, which serialises its pushes and sends the
            # configuration it runs by then.
            await entry.session.reconfigure_subagents(adapter)

    def _tree_holds_a_log(self, state: RuntimeStateV3, session_root: Path) -> bool:
        lifecycle = state.lifecycle
        children = (
            lifecycle.ordered_child_session_ids
            if isinstance(lifecycle, DeletingSessionTree)
            else _tree_child_session_ids(state, session_root)
        )
        return any(self._store(child_id).is_log for child_id in children)

    @_changes_stored_sessions("session_id")
    async def delete(self, session_id: str) -> HarnessSessionDeleteResult:  # noqa: PLR0912, PLR0914, PLR0915 - one cohesive delete path
        """Delete one root and every durable child, with the root removed last."""
        self._guard_open()
        live = self._live_session(session_id)
        if live is not None and live.ephemeral:
            await self._close_session(live)
            return HarnessSessionDeleteResult(
                root_session_id=session_id, deleted_session_ids=(session_id,)
            )

        retained = self._tree_deletion_leases.get(session_id)
        attached_root_lease: SessionLease | None = None
        if live is not None:
            runtime = live._runtime_for_host()
            if isinstance(runtime.identity, SubagentSessionIdentity):
                raise HarnessChildSessionRequiresParentError(session_id, "deleted")
            # Before anything closes: refused, the session stays open.
            if await asyncio.to_thread(
                lambda: self._tree_holds_a_log(
                    runtime.runtime_state, runtime.session_root
                )
            ):
                raise HarnessStoreRequiresNewerWriterError(session_id)
            await self._prepare_live_tree_delete(live)
            attached_root_lease = live._detach_lease_for_tree_deletion()
            try:
                await self._close_session(live)
            except BaseException:
                await asyncio.to_thread(attached_root_lease.release)
                raise

        leases = retained
        if leases is None:
            leases = _TreeDeletionLeases(
                root=(
                    attached_root_lease
                    if attached_root_lease is not None
                    else await asyncio.to_thread(
                        SessionLease(self._storage_root, session_id).acquire
                    )
                ),
                children={},
            )
        retain_after_failure = attached_root_lease is not None or retained is not None
        leases_ready = retained is not None
        succeeded = False
        try:
            store = self._store(session_id)
            if not store.exists:
                if not await asyncio.to_thread(store.session_root.exists):
                    raise HarnessSessionNotFoundError(session_id)
                remnant = await asyncio.to_thread(store.inspect_remnant)
                if remnant.has_logs:
                    raise HarnessStoreRequiresNewerWriterError(session_id)
                if not remnant.is_local_harness and not leases.children:
                    raise HarnessSessionNotFoundError(session_id)
                if remnant.is_subagent:
                    raise HarnessChildSessionRequiresParentError(session_id, "deleted")
                # Clean up remnants left by a previously interrupted delete
                # that unlinked CURRENT before failing mid-rmtree.
                deleted_children = tuple(
                    sorted(set(remnant.planned_children) | set(leases.children))
                )
                await self._acquire_child_deletion_leases(leases, deleted_children)
                leases_ready = True
                if retain_after_failure:
                    self._tree_deletion_leases[session_id] = leases
                for child_session_id in deleted_children:
                    await self._delete_child_session(session_id, child_session_id)
                await _maintenance_io(store.delete)
                succeeded = True
                return HarnessSessionDeleteResult(
                    root_session_id=session_id,
                    deleted_session_ids=(*deleted_children, session_id),
                )
            stored = await asyncio.to_thread(store.load)
            # A newer build's forks may still read this log's pool.
            if stored.is_log or await asyncio.to_thread(
                self._tree_holds_a_log, stored.runtime_state, store.session_root
            ):
                raise HarnessStoreRequiresNewerWriterError(session_id)
            if isinstance(stored.runtime_state.identity, SubagentSessionIdentity):
                raise HarnessChildSessionRequiresParentError(session_id, "deleted")
            stored = await asyncio.to_thread(
                self._prepare_stored_tree_delete, store, stored
            )
            lifecycle = stored.runtime_state.lifecycle
            if isinstance(lifecycle, DeletingSessionTree):
                planned = tuple(lifecycle.ordered_child_session_ids)
                remaining = planned[len(lifecycle.deleted_child_session_ids) :]
            elif _tree_child_session_ids(stored.runtime_state, store.session_root):
                raise RuntimeError("root Session did not enter tree deletion")
            else:
                planned, remaining = (), ()
            await self._acquire_child_deletion_leases(leases, remaining)
            leases_ready = True
            if retain_after_failure:
                self._tree_deletion_leases[session_id] = leases

            for child_session_id in remaining:
                await self._delete_child_session(session_id, child_session_id)
                lifecycle = stored.runtime_state.lifecycle
                if not isinstance(lifecycle, DeletingSessionTree):
                    raise RuntimeError("root Session lost its tree-deletion plan")
                updated_lifecycle = lifecycle.model_copy(
                    update={
                        "deleted_child_session_ids": [
                            *lifecycle.deleted_child_session_ids,
                            child_session_id,
                        ]
                    }
                )
                stored = await asyncio.to_thread(
                    self._write_stored_lifecycle, store, stored, updated_lifecycle
                )

            deleted = (*planned, session_id)
            # A cancelled caller returns only once the removal is done, so it sees
            # the root's folder as the removal left it.
            await _maintenance_io(store.delete)
            succeeded = True
            return HarnessSessionDeleteResult(
                root_session_id=session_id, deleted_session_ids=deleted
            )
        except (
            HarnessChildSessionRequiresParentError,
            HarnessSessionNotFoundError,
            HarnessStoreRequiresNewerWriterError,
        ):
            raise
        except (HarnessSessionDeleteError, asyncio.CancelledError):
            raise
        except BaseException as exc:
            raise HarnessSessionDeleteError(session_id, str(exc)) from exc
        finally:
            self._retire_read_stores((session_id, *leases.children))
            if succeeded or not (retain_after_failure and leases_ready):
                self._tree_deletion_leases.pop(session_id, None)
                for child_session_id in reversed(sorted(leases.children)):
                    await asyncio.to_thread(leases.children[child_session_id].release)
                await asyncio.to_thread(leases.root.release)

    async def _acquire_child_deletion_leases(
        self, leases: _TreeDeletionLeases, child_session_ids: Sequence[str]
    ) -> None:
        for child_session_id in child_session_ids:
            if child_session_id in leases.children:
                continue
            child = self._live_session(child_session_id)
            if child is not None:
                await self._close_session(child)
            lease = await asyncio.to_thread(
                SessionLease(self._storage_root, child_session_id).acquire
            )
            leases.children[child_session_id] = lease

    async def _delete_child_session(
        self, parent_session_id: str, child_session_id: str
    ) -> None:
        child_store = self._store(child_session_id)
        if child_store.exists:
            child_stored = await asyncio.to_thread(child_store.load)
            if child_stored.is_log:
                raise HarnessStoreRequiresNewerWriterError(parent_session_id)
            child_identity = child_stored.runtime_state.identity
            if not (
                isinstance(child_identity, SubagentSessionIdentity)
                and child_identity.parent_session_id == parent_session_id
            ):
                raise HarnessSessionDeleteError(
                    parent_session_id,
                    f"Child Session ownership mismatch: {child_session_id}",
                )
            await asyncio.to_thread(child_store.delete)
        elif await asyncio.to_thread(child_store.session_root.exists):
            child_remnant = await asyncio.to_thread(child_store.inspect_remnant)
            if child_remnant.has_logs:
                raise HarnessStoreRequiresNewerWriterError(parent_session_id)
            # Clean up remnants left by a previously interrupted child delete,
            # even if rmtree already removed generations/, journal/, and chunks/.
            await asyncio.to_thread(child_store.delete)

    async def _prepare_live_tree_delete(
        self, session: UnifiedHarnessSessionBackend
    ) -> None:
        runtime = session._runtime_for_host()

        def prepare(state: RuntimeStateV3) -> RuntimeStateV3:
            plan = _tree_deletion_plan(state, runtime.session_root)
            if plan is None:
                return state
            return state.model_copy(update={"lifecycle": plan})

        await runtime.update_runtime_state(prepare)

    @staticmethod
    def _prepare_stored_tree_delete(
        store: UnifiedSessionStore, stored: StoredSession
    ) -> StoredSession:
        plan = _tree_deletion_plan(stored.runtime_state, store.session_root)
        if plan is None:
            return stored
        return UnifiedHarnessSessionBackendHost._write_stored_lifecycle(
            store, stored, plan
        )

    @staticmethod
    def _write_stored_lifecycle(
        store: UnifiedSessionStore,
        stored: StoredSession,
        lifecycle: DeletingSessionTree,
    ) -> StoredSession:
        state = stored.runtime_state.model_copy(update={"lifecycle": lifecycle})
        # A stored session loaded with a pending journal carries a runtime
        # sequence advanced past the last projection record, so its runtime and
        # projection snapshot sequences differ. write_generation rejects that
        # pair, so re-baseline the projection onto the runtime sequence the way
        # every other generation write does before folding the journal.
        projection_state = stored.projection_state.model_copy(
            update={"snapshot_sequence": state.snapshot_sequence}
        )
        store.write_generation(
            checkpoint=stored.checkpoint,
            runtime_state=state,
            projection_state=projection_state,
            # No Core is ever restored from a generation written on the way to
            # `rmtree`, so nothing here can be kept. Saying so prunes the ledger,
            # which is what lets an oversized Session be republished at all.
            core_action_ids=frozenset(),
        )
        return store.load()

    async def close_session(self, session: UnifiedHarnessSessionBackend) -> None:
        if not isinstance(session, _SessionAttachment):
            raise TypeError("close_session takes a Session returned by this Host")
        await session.close()

    async def shutdown(self) -> None:  # noqa: PLR0912 - tears every subsystem down in order
        if self._closed:
            return
        self._closed = True
        self._read_stores.release(self._read_store_owner)
        orphan_diagnostic_tasks = tuple(self._orphan_diagnostic_tasks.values())
        self._orphan_diagnostic_tasks.clear()
        for task in orphan_diagnostic_tasks:
            task.cancel()
        if orphan_diagnostic_tasks:
            await asyncio.gather(*orphan_diagnostic_tasks, return_exceptions=True)
        cleanup_task = self._cleanup_task
        if cleanup_task is not None:
            cleanup_task.cancel()
            await asyncio.gather(cleanup_task, return_exceptions=True)
        async with self._registry_lock:
            entries = list(self._sessions.values())
        errors: list[BaseException] = []
        # A root Runtime owns its child shutdown through SubagentController.
        # Closing every registered Session concurrently can therefore enter a
        # child's non-reentrant shutdown both directly and through its parent.
        # Serialize the Host drain so each controller-owned child is fully
        # unloaded before another registered Session is considered.
        for entry in entries:
            try:
                await self._close_session(entry.session)
            except BaseException as exc:
                errors.append(exc)
        async with self._registry_lock:
            remaining = list(self._sessions.values())
            self._sessions.clear()
            for entry in remaining:
                self._unregister_open(entry.session)
                entry.closed.set()
        await self._flush_summary_writes()
        deletion_leases = list(self._tree_deletion_leases.values())
        self._tree_deletion_leases.clear()
        for leases in deletion_leases:
            for child_session_id in reversed(sorted(leases.children)):
                try:
                    await asyncio.to_thread(leases.children[child_session_id].release)
                except BaseException as exc:
                    errors.append(exc)
            try:
                await asyncio.to_thread(leases.root.release)
            except BaseException as exc:
                errors.append(exc)
        # After the drain: every Session released its lease above, so a surviving process
        # is one no Session accounted for.
        with self._mcp_stdio_pool_lock:
            pools = [*self._retired_mcp_stdio_pools, self._mcp_stdio_pool]
            self._retired_mcp_stdio_pools.clear()
            self._mcp_stdio_pool = None
            self._borrowed_mcp_stdio_pool = None
        for pool in pools:
            if pool is None:
                continue
            try:
                await pool.aclose()
            except BaseException as exc:
                errors.append(exc)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("Failed to close Unified Harness sessions", errors)

    def _create(
        self,
        session_id: str,
        metadata: SessionMetadataV1,
        lease: SessionLease,
        plugins: SessionPluginBinding,
        hook_handlers: HookHandlers | None = None,
        adapter_config: LocalRuntimeAdapterConfig | None = None,
    ) -> tuple[UnifiedHarnessSessionBackend, StoredSession]:
        stored = self._write_initial_store(
            session_id, [], None, metadata, plugins=plugins
        )
        return (
            self._bind(
                stored,
                lease,
                plugins,
                hook_handlers,
                adapter_config_override=adapter_config,
            ),
            stored,
        )

    def _write_initial_store(
        self,
        session_id: str,
        history: list[InteropHistoryMessageV1],
        provenance: ImportProvenanceV1 | None,
        metadata: SessionMetadataV1,
        *,
        created_at: int | None = None,
        config: RustHarnessConfig | None = None,
        identity: SessionIdentity | None = None,
        public_state: PublicSessionState | None = None,
        plugins: SessionPluginBinding | None = None,
        subagents: SubagentRuntimeState | None = None,
    ) -> StoredSession:
        created_at = created_at or _now_milliseconds()
        plugins = plugins or empty_plugin_binding()
        checkpoint = _create_checkpoint(
            session_id,
            history,
            config
            or self._runtime_config(
                session_id, metadata.hook_bindings, plugins=plugins
            ),
            attachments_root=self._attachments_root(session_id),
        )
        state = public_state or _public_state(session_id, created_at, history, metadata)
        runtime_state = empty_runtime_state(
            session_id,
            snapshot_sequence=0,
            plugin_lock=plugins.lock,
            cwd=metadata.cwd,
            pins=metadata.pin_values(),
            root_session_id=metadata.root_session_id,
            parent_session_id=metadata.parent_session_id,
            hook_bindings=metadata.hook_bindings,
            identity=identity,
            subagent_spawn_key=metadata.subagent_spawn_key,
            subagent_template_digest=metadata.subagent_template_digest,
            subagent_policy_ceiling_digest=metadata.subagent_policy_ceiling_digest,
            subagents=subagents,
        ).model_copy(
            update={"import_provenance": provenance, "session_metadata": metadata}
        )
        projection_state = ProjectionStateV1(
            session_id=session_id, snapshot_sequence=0, watermark=0, snapshot=state
        )
        store = self._store(session_id)
        store.write_generation(
            checkpoint=checkpoint,
            runtime_state=runtime_state,
            projection_state=projection_state,
        )
        return store.load()

    def _create_ephemeral(  # noqa: PLR0914, PLR0915 - composition root
        self,
        session_id: str,
        metadata: SessionMetadataV1,
        lease: SessionLease,
        plugins: SessionPluginBinding,
        hook_handlers: HookHandlers | None = None,
        initial_public_history: Sequence[JsonObject] = (),
        session_config: SessionConfig | None = None,
        *,
        subagents: _SubagentSnapshot | None = None,
    ) -> UnifiedHarnessSessionBackend:
        created_at = _now_milliseconds()
        session: UnifiedHarnessSessionBackend | None = None
        adapter_config = session_config.local if session_config is not None else None
        workspace, adapter_config = self._resolve_local_config(
            metadata.cwd, adapter_config
        )
        action_config = adapter_config or LocalRuntimeAdapterConfig(workspace=workspace)
        subagents = subagents or self._resolved_subagents()
        runtime_config_template = (
            session_config.core if session_config is not None else subagents.template
        )
        # Resolve the handler registry now and bake it into the adapter below:
        # promote() runs later, and a subsequent lifecycle op could replace the
        # Host-global registry before then, leaving this session with handlers that
        # do not match the bindings its Core carries. The session's foreign handlers
        # are merged with the Host-global builtins (see merge_hook_handlers) so a
        # session with user hooks still runs always-bound builtins.
        handlers = (
            merge_hook_handlers(self._hook_handlers, hook_handlers)
            if hook_handlers is not None
            else self._hook_handlers
        )
        # Only foreign hooks surface public notices (see _emits_run_notices).
        foreign_ids = (
            foreign_binding_ids(hook_handlers)
            if hook_handlers is not None
            else frozenset()
        )

        def publish_event(event: JsonObject) -> None:
            if session is None:
                raise RuntimeError("Ephemeral session is not bound")
            session._publish_event(event)

        def publish_mcp_event(
            signal: MCPAuthorizationRequiredSignal | ToolsLeftOutSignal,
        ) -> None:
            if isinstance(signal, ToolsLeftOutSignal):
                publish_event(_tools_left_out_notice(signal))
                return
            publish_event({
                "type": "mcp_authorization_required",
                "serverName": signal.server_name,
                "reason": signal.reason,
                "descriptorRevision": signal.descriptor_revision,
                "observedConnectionRevision": signal.observed_connection_revision,
            })

        def publish_connector_event(
            signal: ConnectorAuthorizationRequiredSignal | ToolsLeftOutSignal,
        ) -> None:
            if isinstance(signal, ToolsLeftOutSignal):
                publish_event(_tools_left_out_notice(signal))
                return
            publish_event({
                "type": "connector_authorization_required",
                "rawConnectorId": signal.raw_connector_id,
                "alias": signal.alias,
                "acceptedCatalogRevision": signal.accepted_catalog_revision,
                "action": signal.action,
                "reason": signal.reason,
            })

        mcp_runtime = self._new_mcp_runtime(
            event_sink=publish_mcp_event, session_id=session_id
        )
        connector_runtime = self._new_connector_runtime(
            event_sink=publish_connector_event,
            session_id=session_id,
            metadata=lambda: connector_metadata(
                None if session is None else session.adapter_config
            ),
        )
        mcp_executor = McpToolExecutor(mcp_runtime) if mcp_runtime is not None else None
        connector_executor = (
            build_connector_action_executor(connector_runtime)
            if connector_runtime is not None
            else None
        )

        registered_groups = _registered_group_names(
            self._provided_tool_groups, runtime_config_template.capabilities, plugins
        )
        registered_executors = _session_provided_tool_executors(
            self._provided_tool_groups, registered_groups, session_id
        )
        client_tools = SessionClientTools(session_id)

        async def execute_provided_tool(
            action: RustProvidedToolCallAction,
        ) -> RustEvent:
            if _client_answers(client_tools, action, adapter_config):
                if session is not None and _asks_user_question(action):
                    await session._close_stored_user_input(action)
                return await client_tools.call(action)
            if _asks_user_question(action):
                if session is None:
                    raise RuntimeError("Session is not ready for user input")
                return await session._request_user_input(action)
            registered = _executor_for_group(
                self._provided_tool_groups,
                registered_executors,
                action.call.group_name,
                session_id,
            )
            if registered is not None:
                return await registered(action)
            if connector_executor is not None and action.call.group_name.startswith(
                "connector_"
            ):
                return await connector_executor(action)
            if mcp_executor is not None:
                return await mcp_executor(action)
            if connector_executor is not None:
                return await connector_executor(action)
            raise RuntimeError("No provided-tool executor is configured")

        provided_tool_executor = (
            execute_provided_tool
            if mcp_executor is not None
            or connector_executor is not None
            or registered_executors
            or _declares_client_tools(adapter_config)
            or _has_provided_tool(
                runtime_config_template.capabilities,
                group_name=USER_QUESTION_GROUP,
                tool_name=USER_QUESTION_TOOL,
            )
            else None
        )
        # Every Host-registered group's mode, not just the ones advertised at
        # start: a plugin enabled mid-session is gated at its own pinned bar on
        # its first call, and Core only calls groups it advertises anyway.
        provided_tool_modes = _session_provided_tool_modes(
            self._provided_tool_groups, frozenset(self._provided_tool_groups)
        )
        # Built before the session so the session can own the handle. An ephemeral
        # session can be re-configured before it is ever promoted, so the adapter has to
        # outlive ``promote`` rather than be built by it. The provided-tool executor
        # (MCP + connectors) and the (builtins-merged) foreign hook handlers are baked in.
        action_adapter = (
            _LocalActionState(
                action_config,
                None,
                provided_tool_executor,
                handlers,
                session_id,
                filesystem_root=self._session_root(session_id),
                parent_session_id=metadata.parent_session_id,
                main_session=metadata.subagent_spawn_key is None,
                foreign_binding_ids=foreign_ids,
                provided_tool_modes=provided_tool_modes,
                declared_tool_groups=lambda: client_tools.group_names,
            )
            if adapter_config is not None
            or provided_tool_executor is not None
            or has_hook_handlers(handlers)
            else None
        )

        # Resolved once at promotion, for the agent types it advertises, the
        # ceiling it stores and the subagents it opens.
        promoted_base: tuple[
            ResolvedSubagentConfiguration | None, LocalRuntimeAdapterConfig | None
        ] = (None, None)
        promoted_subagents: ResolvedSubagentConfiguration | None = None

        def promote(plugins: SessionPluginBinding) -> DurableSessionRuntime:
            assert session is not None
            nonlocal runtime_config_template, promoted_base, promoted_subagents
            # Promotion consumes the session's latest paired Core/adapter
            # configuration so every derived view of its workspace moves together.
            runtime_config_template = session.configuration_over(
                runtime_config_template
            )
            current_adapter_config = session.adapter_config or adapter_config
            resolved_subagents = self._subagents_for_session(
                current_adapter_config, config=runtime_config_template
            )
            runtime_config_template = (
                resolved_subagents.root_config
                if resolved_subagents is not None
                else runtime_config_template
            )
            base_capabilities = self._capabilities_with_hooks(
                metadata.hook_bindings, config=runtime_config_template
            )
            # Fold the session's hook bindings into the base capabilities so a later
            # MCP/connector snapshot reconfigure preserves them (see the durable ``_bind``
            # path). Connectors are NOT folded here: the merge re-adds them from the live
            # snapshot, so a connector-bearing base would double-register a tool group.
            runtime_config = runtime_config_template.model_copy(
                update={
                    "task_id": session_id,
                    "plugins": list(plugins.definitions),
                    "capabilities": _merge_integration_capabilities(
                        base_capabilities,
                        mcp_snapshot=(
                            mcp_runtime.snapshot if mcp_runtime is not None else None
                        ),
                        connector_snapshot=(
                            connector_runtime.snapshot
                            if connector_runtime is not None
                            else None
                        ),
                    ),
                },
                deep=True,
            )
            client_tools.withhold(runtime_config)
            runtime_config = client_tools.over_config(runtime_config)
            # The plugin sets folded in above were never filtered, and this path does
            # not reach ``_runtime_config``. Without this a promoted session advertises
            # agent types nothing can spawn.
            promoted_base = (resolved_subagents, current_adapter_config)
            promoted_subagents = _extend_subagent_bindings(*promoted_base, plugins)
            runtime_config = advertise_bound_agent_types(
                runtime_config,
                promoted_subagents.bindings if promoted_subagents is not None else {},
            )
            stored = self._write_initial_store(
                session_id,
                [],
                None,
                metadata,
                created_at=created_at,
                config=runtime_config,
                public_state=session._state_for_host(),
                plugins=plugins,
                # The controller the first turn opens finds this state and saves
                # nothing, so that turn waits for one generation write, not two.
                subagents=(
                    SubagentRuntimeState(
                        policy_ceiling=promoted_subagents.policy_ceiling
                    )
                    if promoted_subagents is not None
                    else None
                ),
            )
            if session_id in self._owners:
                write_owner(self._session_root(session_id), self._owners[session_id])
            store = self._leased_store(session_id, lease)
            runtime_holder: list[DurableSessionRuntime] = []
            process_manager = self._new_process_manager(
                store,
                current_adapter_config,
                lambda snapshot: runtime_holder[0].submit_terminal_snapshot(snapshot),
            )
            runtime = DurableSessionRuntime.restore(
                config=with_idle_start_guidance(
                    runtime_config,
                    current_adapter_config,
                    root=stored.runtime_state.identity.kind != "subagent",
                ),
                store=store,
                stored=stored,
                event_sink=publish_event,
                process_manager=process_manager,
                process_config=current_adapter_config,
                process_gate=(
                    action_adapter.gate_process_call
                    if action_adapter is not None
                    else None
                ),
                facts=session.facts,
                turn_start_response=turn_start_response,
            )
            runtime_holder.append(runtime)
            runtime.configure_asked_again_provided_tools(client_tools.serves)
            client_tools.own_tool_groups = _own_tool_groups(
                base_capabilities, mcp_runtime, connector_runtime
            )
            client_tools.integration_group_names = _integration_group_names(
                mcp_runtime, connector_runtime
            )
            if mcp_runtime is not None:

                async def accept_mcp_snapshot(snapshot: MCPRouteSnapshot) -> None:
                    await runtime.reconfigure_capability_dimension(
                        _integration_capability_update(
                            base_capabilities,
                            declared=client_tools,
                            mcp_snapshot=lambda: snapshot,
                            connector_snapshot=lambda: (
                                connector_runtime.snapshot
                                if connector_runtime is not None
                                else None
                            ),
                        )
                    )

                mcp_runtime.bind_snapshot_acceptor(accept_mcp_snapshot)
            if connector_runtime is not None:

                async def accept_connector_snapshot(
                    snapshot: ConnectorRouteSnapshot,
                ) -> None:
                    await runtime.reconfigure_capability_dimension(
                        _integration_capability_update(
                            base_capabilities,
                            declared=client_tools,
                            mcp_snapshot=lambda: (
                                mcp_runtime.snapshot
                                if mcp_runtime is not None
                                else None
                            ),
                            connector_snapshot=lambda: snapshot,
                        )
                    )

                connector_runtime.bind_snapshot_acceptor(accept_connector_snapshot)
            if action_adapter is not None:
                _bind_local_actions(runtime, action_adapter, publish_event)
                if streams_tool_output(metadata.hook_bindings, foreign_ids):
                    action_adapter.bind_tool_output_sink(
                        runtime.append_provisional_tool_output
                    )
                if streams_provisional_content(handlers, metadata.hook_bindings):
                    action_adapter.bind_completion_delta_sink(
                        runtime.append_provisional_completion_content
                    )
            if connector_runtime is not None:
                bound_connector_runtime = connector_runtime

                async def publish_connector_authorization_after_action(
                    action: object, _event: object
                ) -> None:
                    if not isinstance(action, RustProvidedToolCallAction):
                        return
                    await bound_connector_runtime.publish_pending_authorization(
                        group_name=action.call.group_name,
                        tool_name=action.call.tool_name,
                    )

                runtime.configure_action_applied_sink(
                    publish_connector_authorization_after_action
                )
            return runtime

        async def initialize_subagents_on_promote(
            runtime: DurableSessionRuntime,
        ) -> None:
            if promoted_subagents is None:
                return
            # Opens on the bindings whose ceiling the promotion stored, so the
            # controller finds its state saved and writes nothing.
            await self._open_subagent_controller(
                runtime, promoted_subagents, *promoted_base
            )

        session = UnifiedHarnessSessionBackend(
            session_id,
            created_at,
            workspace=workspace,
            attachments_root=self._attachments_root(session_id),
            state=_public_state(session_id, created_at, [], metadata).model_copy(
                update={
                    "history": LatestPublicHistoryPage(
                        entries=_rehome_public_history(
                            initial_public_history, session_id
                        ),
                        cursor=HistoryCursor(),
                    )
                }
            ),
            lease=lease,
            mcp_runtime=mcp_runtime,
            connector_runtime=connector_runtime,
            on_work_state_changed=self._session_work_state_changed,
            discard_on_shutdown=self._discard,
            promote_on_start=promote,
            initialize_subagents_on_promote=initialize_subagents_on_promote,
            pending_plugin_binding=plugins,
            plugin_provider=self._plugin_provider,
            session_metadata=metadata,
            action_adapter=action_adapter,
            adapter_config=action_config
            if action_adapter is not None
            else adapter_config,
            core_config=runtime_config_template,
            foreign_hook_handlers=hook_handlers,
            client_tools=client_tools,
            release_plugins=self._release_plugins(session_id),
            read_plugin_info=self._read_plugin_info(session_id),
            on_reconfigure_subagents=lambda cfg, sid=session_id: (
                self.reconfigure_subagents(sid, cfg)
            ),
        )
        if action_adapter is not None:
            action_adapter.bind_approval_requester(session._request_approval)
            action_adapter.bind_retry_sink(session._set_provider_retry)
            action_adapter.bind_image_limit_refusal_sink(
                session._report_image_limit_refusal
            )
        return session

    def _import_legacy(
        self,
        session_id: str,
        reference: LegacySessionReference | None,
        hook_bindings: Sequence[RustHarnessHookBinding] | None = None,
        hook_handlers: HookHandlers | None = None,
    ) -> tuple[UnifiedHarnessSessionBackend, StoredSession]:
        loader = self._legacy_source_loader
        if loader is None:
            raise HarnessSessionNotFoundError(session_id)
        try:
            source = loader(session_id)
        except Exception as exc:
            raise HarnessInvalidMigrationSourceError(
                session_id,
                "legacy",
                f"Failed to inspect legacy session {session_id}: {exc}",
            ) from exc
        if source.state == "absent":
            raise HarnessSessionNotFoundError(session_id)
        if source.state == "recoverable":
            raise HarnessUnfinishedMigrationError(session_id, "legacy")
        if source.state == "invalid":
            raise HarnessInvalidMigrationSourceError(
                session_id,
                "legacy",
                source.error or f"Legacy session is not importable: {session_id}",
            )
        source_reference = source.reference or reference
        if source_reference is None:
            source_reference = LegacySessionReference(session_id=session_id, cwd="")
        if source_reference.session_id != session_id:
            raise HarnessInvalidMigrationSourceError(
                session_id,
                "legacy",
                "Legacy source resolver and exporter returned different session IDs",
            )
        if (
            source.store_revision is None
            or source.history is None
            or source.error is not None
        ):
            raise HarnessInvalidMigrationSourceError(
                session_id,
                "legacy",
                f"Legacy importer returned an incomplete source: {session_id}",
            )
        try:
            history = _INTEROP_HISTORY_ADAPTER.validate_python(source.history)
        except Exception as exc:
            raise HarnessInvalidMigrationSourceError(
                session_id,
                "legacy",
                f"Legacy committed history is invalid: {session_id}: {exc}",
            ) from exc
        export = committed_history(
            LegacyInteropSourceV1(
                session_id=source_reference.session_id,
                store_revision=source.store_revision,
            ),
            history,
        )
        provenance = ImportProvenanceV1(
            source=export.source,
            history_sha256=export.history_sha256,
            imported_at=_timestamp(),
        )
        target_session_id = generate_session_id()
        target_lease = SessionLease(self._storage_root, target_session_id).acquire()
        logger.info(
            "Unified session import source validated",
            extra={
                "harness_backend": "unified",
                "session_id": target_session_id,
                "source_backend": "legacy",
                "source_session_id": session_id,
                "source_fingerprint": export.history_sha256,
                "import_outcome": "validated",
            },
        )
        try:
            stored = self._write_initial_store(
                target_session_id,
                history,
                provenance,
                SessionMetadataV1(
                    cwd=source_reference.cwd,
                    root_session_id=target_session_id,
                    # A session imported from a legacy id carries the caller's
                    # freshly compiled bindings so its Core fires hooks from the
                    # first turn, matching a native start/resume.
                    hook_bindings=list(hook_bindings) if hook_bindings else [],
                ).model_copy(update=source.pin_values()),
            )
            return self._bind(stored, target_lease, None, hook_handlers), stored
        except BaseException:
            target_lease.release()
            raise

    def _rebind_hook_bindings(
        self,
        store: UnifiedSessionStore,
        stored: StoredSession,
        hook_bindings: Sequence[RustHarnessHookBinding],
    ) -> StoredSession:
        """Re-supply fresh hook bindings on a clean-exit resume.

        Only a quiescent session with an empty journal is rebound: there is nothing to
        replay, so changing the Core's bindings cannot diverge. A crash-mid-turn session
        (non-empty journal) keeps its persisted bindings so replay stays deterministic;
        the edited hooks then apply on its next clean session. The fresh set is
        journalled, so a subsequent crash replays against the bindings the Core
        actually ran with, and the resume's own fold publishes it. A resume that
        fails before that fold leaves the record in the journal: the next resume
        keeps those hooks and, the journal not being empty, loads in full once.
        """
        fresh = list(hook_bindings)
        metadata = stored.runtime_state.session_metadata
        if list(metadata.hook_bindings) == fresh:
            return stored
        if not stored.runtime_state.quiescent or stored.journal:
            return stored
        store.relocate_session(
            metadata.model_copy(update={"hook_bindings": fresh}),
            stored.runtime_state.plugin_lock,
            stored.projection_state.watermark,
            (),
        )
        return store.load()

    def _bind(  # noqa: PLR0913, PLR0914, PLR0915 - composition root
        self,
        stored: StoredSession,
        lease: SessionLease,
        plugins: SessionPluginBinding | None = None,
        hook_handlers: HookHandlers | None = None,
        *,
        runtime_config_override: RustHarnessConfig | None = None,
        capability_base: RustHarnessCapabilitySet | None = None,
        adapter_config_override: LocalRuntimeAdapterConfig | None = None,
        integrations_enabled: bool = True,
        cached_from: UnifiedSessionStore | None = None,
        proven: _ProvenRestore | None = None,
        inherited_client_tools: Sequence[RustToolGroupDefinition] | None = None,
        inherits_client_tools: bool = True,
    ) -> UnifiedHarnessSessionBackend:
        """Bind a stored Session to a live Runtime.

        The tools a Session API client declared are read back from the Session's
        saved configuration when the Session API serves it, or, for a subagent,
        taken from its parent (``inherited_client_tools``).
        """
        public = stored.projection_state.snapshot.session
        pending_events: list[JsonObject] = []
        session: UnifiedHarnessSessionBackend | None = None

        def publish_event(event: JsonObject) -> None:
            if session is None:
                pending_events.append(event)
                return
            session._publish_event(event)

        workspace, adapter_config = self._resolve_local_config(
            stored.runtime_state.session_metadata.cwd,
            adapter_config_override or self._adapter_config(),
        )
        action_config = adapter_config or LocalRuntimeAdapterConfig(workspace=workspace)

        def publish_mcp_event(
            signal: MCPAuthorizationRequiredSignal | ToolsLeftOutSignal,
        ) -> None:
            if isinstance(signal, ToolsLeftOutSignal):
                publish_event(_tools_left_out_notice(signal))
                return
            publish_event({
                "type": "mcp_authorization_required",
                "serverName": signal.server_name,
                "reason": signal.reason,
                "descriptorRevision": signal.descriptor_revision,
                "observedConnectionRevision": signal.observed_connection_revision,
            })

        def publish_connector_event(
            signal: ConnectorAuthorizationRequiredSignal | ToolsLeftOutSignal,
        ) -> None:
            if isinstance(signal, ToolsLeftOutSignal):
                publish_event(_tools_left_out_notice(signal))
                return
            publish_event({
                "type": "connector_authorization_required",
                "rawConnectorId": signal.raw_connector_id,
                "alias": signal.alias,
                "acceptedCatalogRevision": signal.accepted_catalog_revision,
                "action": signal.action,
                "reason": signal.reason,
            })

        mcp_runtime = (
            self._new_mcp_runtime(
                event_sink=publish_mcp_event, session_id=stored.manifest.session_id
            )
            if integrations_enabled
            else None
        )
        connector_runtime = (
            self._new_connector_runtime(
                event_sink=publish_connector_event,
                session_id=stored.manifest.session_id,
                metadata=lambda: connector_metadata(
                    None if session is None else session.adapter_config
                ),
            )
            if integrations_enabled
            else None
        )
        mcp_executor = McpToolExecutor(mcp_runtime) if mcp_runtime is not None else None
        connector_executor = (
            build_connector_action_executor(connector_runtime)
            if connector_runtime is not None
            else None
        )

        runtime_config = (
            runtime_config_override
            or (proven.config if proven is not None else None)
            or self._runtime_config(
                stored.manifest.session_id,
                stored.runtime_state.session_metadata.hook_bindings,
                plugins=plugins,
            )
        )
        registered_groups = _registered_group_names(
            self._provided_tool_groups, runtime_config.capabilities, plugins
        )
        registered_executors = _session_provided_tool_executors(
            self._provided_tool_groups, registered_groups, stored.manifest.session_id
        )
        client_tools = SessionClientTools(
            stored.manifest.session_id,
            groups=(
                tuple(inherited_client_tools)
                if inherited_client_tools is not None
                # Only a Session the Session API serves has a client to answer
                # the tools it declared: reopened without it (the switch turned
                # off), the Host's own groups serve the Session again.
                else _saved_client_tool_groups(stored, publish_event)
                if _declares_client_tools(adapter_config)
                else ()
            ),
        )
        identity = stored.runtime_state.identity
        if isinstance(identity, SubagentSessionIdentity) and inherits_client_tools:
            client_tools.inherited = partial(
                self._declared_client_tools, identity.parent_session_id
            )
        own_capabilities = runtime_config.capabilities
        client_tools.withhold(runtime_config)
        runtime_config = client_tools.over_config(runtime_config)

        async def execute_provided_tool(
            action: RustProvidedToolCallAction,
        ) -> RustEvent:
            if _client_answers(client_tools, action, adapter_config):
                if session is not None and _asks_user_question(action):
                    await session._close_stored_user_input(action)
                return await client_tools.call(action)
            if _asks_user_question(action):
                if session is None:
                    raise RuntimeError("Session is not ready for user input")
                return await session._request_user_input(action)
            registered = _executor_for_group(
                self._provided_tool_groups,
                registered_executors,
                action.call.group_name,
                stored.manifest.session_id,
            )
            if registered is not None:
                return await registered(action)
            if connector_executor is not None and action.call.group_name.startswith(
                "connector_"
            ):
                return await connector_executor(action)
            if mcp_executor is not None:
                return await mcp_executor(action)
            if connector_executor is not None:
                return await connector_executor(action)
            raise RuntimeError("No provided-tool executor is configured")

        provided_tool_executor = (
            execute_provided_tool
            if mcp_executor is not None
            or connector_executor is not None
            or registered_executors
            or client_tools.groups
            or _declares_client_tools(adapter_config)
            or _has_provided_tool(
                runtime_config.capabilities,
                group_name=USER_QUESTION_GROUP,
                tool_name=USER_QUESTION_TOOL,
            )
            else None
        )
        # Every Host-registered group's mode, not just the ones advertised at
        # resume: a plugin enabled mid-session is gated at its own pinned bar on
        # its first call, and Core only calls groups it advertises anyway.
        provided_tool_modes = _session_provided_tool_modes(
            self._provided_tool_groups, frozenset(self._provided_tool_groups)
        )
        store = self._leased_store(stored.manifest.session_id, lease)
        if cached_from is not None:
            store.adopt_cached_generation(cached_from)
        runtime_holder: list[DurableSessionRuntime] = []
        process_manager = self._new_process_manager(
            store,
            adapter_config,
            lambda snapshot: runtime_holder[0].submit_terminal_snapshot(snapshot),
        )
        runtime = DurableSessionRuntime.restore(
            config=with_idle_start_guidance(
                runtime_config,
                adapter_config,
                root=stored.runtime_state.identity.kind != "subagent",
            ),
            store=store,
            stored=stored,
            event_sink=publish_event,
            process_manager=process_manager,
            process_config=adapter_config,
            turn_start_response=turn_start_response,
            restored_core=proven.take_core() if proven is not None else None,
        )
        runtime_holder.append(runtime)
        # Fold the session's hook bindings into the base capabilities so an MCP/connector
        # snapshot reconfigure preserves them. Connectors are NOT folded here: the merge
        # below re-adds them from the live snapshot, so a connector-bearing base would
        # double-register a tool group. A caller handing in a pre-merged override (fork)
        # passes the connector-free base explicitly; the override itself already carries
        # the snapshot's groups and cannot serve as this base.
        base_capabilities = (
            capability_base
            if capability_base is not None
            else (
                own_capabilities
                if runtime_config_override is not None
                else self._capabilities_with_hooks(
                    stored.runtime_state.session_metadata.hook_bindings
                )
            )
        )
        runtime.configure_asked_again_provided_tools(client_tools.serves)
        client_tools.own_tool_groups = _own_tool_groups(
            base_capabilities, mcp_runtime, connector_runtime
        )
        client_tools.integration_group_names = _integration_group_names(
            mcp_runtime, connector_runtime
        )
        if mcp_runtime is not None:

            async def accept_mcp_snapshot(snapshot: MCPRouteSnapshot) -> None:
                await runtime.reconfigure_capability_dimension(
                    _integration_capability_update(
                        base_capabilities,
                        declared=client_tools,
                        mcp_snapshot=lambda: snapshot,
                        connector_snapshot=lambda: (
                            connector_runtime.snapshot
                            if connector_runtime is not None
                            else None
                        ),
                    )
                )

            mcp_runtime.bind_snapshot_acceptor(accept_mcp_snapshot)
        if connector_runtime is not None:

            async def accept_connector_snapshot(
                snapshot: ConnectorRouteSnapshot,
            ) -> None:
                await runtime.reconfigure_capability_dimension(
                    _integration_capability_update(
                        base_capabilities,
                        declared=client_tools,
                        mcp_snapshot=lambda: (
                            mcp_runtime.snapshot if mcp_runtime is not None else None
                        ),
                        connector_snapshot=lambda: snapshot,
                    )
                )

            connector_runtime.bind_snapshot_acceptor(accept_connector_snapshot)
        # Built before the session so the session can own the handle: swapping
        # config on a live session must reuse this adapter, never rebuild it. The
        # hook registry is baked in here so a resumed session re-attaches its
        # handlers by binding id. The session's foreign handlers are merged with the
        # Host-global builtins (see merge_hook_handlers) so a session with user hooks
        # still runs always-bound builtins; baking it here also means concurrent
        # lifecycle ops cannot race the handler this session binds.
        handlers = (
            merge_hook_handlers(self._hook_handlers, hook_handlers)
            if hook_handlers is not None
            else self._hook_handlers
        )
        # Only foreign hooks surface public notices (see _emits_run_notices).
        foreign_ids = (
            foreign_binding_ids(hook_handlers)
            if hook_handlers is not None
            else frozenset()
        )
        action_adapter = (
            _LocalActionState(
                action_config,
                None,
                provided_tool_executor,
                handlers,
                stored.manifest.session_id,
                filesystem_root=store.session_root,
                parent_session_id=stored.runtime_state.session_metadata.parent_session_id,
                main_session=(
                    stored.runtime_state.session_metadata.subagent_spawn_key is None
                ),
                foreign_binding_ids=foreign_ids,
                provided_tool_modes=provided_tool_modes,
                declared_tool_groups=lambda: client_tools.group_names,
            )
            if adapter_config is not None
            or provided_tool_executor is not None
            or has_hook_handlers(handlers)
            else None
        )
        session = UnifiedHarnessSessionBackend(
            stored.manifest.session_id,
            public.created_at,
            workspace=workspace,
            attachments_root=self._attachments_root(stored.manifest.session_id),
            state=stored.projection_state.snapshot,
            watermark=stored.projection_state.watermark,
            lease=lease,
            runtime=runtime,
            mcp_runtime=mcp_runtime,
            connector_runtime=connector_runtime,
            on_work_state_changed=self._session_work_state_changed,
            action_adapter=action_adapter,
            adapter_config=action_config
            if action_adapter is not None
            else adapter_config,
            plugin_provider=self._plugin_provider,
            release_plugins=self._release_plugins(stored.manifest.session_id),
            read_plugin_info=self._read_plugin_info(stored.manifest.session_id),
            on_reconfigure_subagents=lambda cfg, sid=stored.manifest.session_id: (
                self.reconfigure_subagents(sid, cfg)
            ),
            foreign_hook_handlers=hook_handlers,
            client_tools=client_tools,
        )
        for event in pending_events:
            session._publish_event(event)
        if action_adapter is not None:
            action_adapter.bind_approval_requester(session._request_approval)
            action_adapter.bind_retry_sink(session._set_provider_retry)
            action_adapter.bind_image_limit_refusal_sink(
                session._report_image_limit_refusal
            )
            _bind_local_actions(runtime, action_adapter, publish_event)
            if streams_tool_output(
                stored.runtime_state.session_metadata.hook_bindings, foreign_ids
            ):
                action_adapter.bind_tool_output_sink(
                    runtime.append_provisional_tool_output
                )
            if streams_provisional_content(
                handlers, stored.runtime_state.session_metadata.hook_bindings
            ):
                action_adapter.bind_completion_delta_sink(
                    runtime.append_provisional_completion_content
                )
        if (
            process_manager is not None
            and adapter_config is not None
            and action_adapter is not None
        ):
            runtime.configure_process_runtime(
                process_manager, adapter_config, action_adapter.gate_process_call
            )
        if connector_runtime is not None:
            bound_connector_runtime = connector_runtime

            async def publish_connector_authorization_after_action(
                action: object, _event: object
            ) -> None:
                if not isinstance(action, RustProvidedToolCallAction):
                    return
                await bound_connector_runtime.publish_pending_authorization(
                    group_name=action.call.group_name, tool_name=action.call.tool_name
                )

            runtime.configure_action_applied_sink(
                publish_connector_authorization_after_action
            )
        return session

    async def _initialize_integrations(
        self,
        session: UnifiedHarnessSessionBackend,
        *,
        push_to_core: bool = True,
        mcp_from_cache: bool = True,
    ) -> None:
        """Resolve MCP and connector catalogs into dispatchable route snapshots.

        With ``push_to_core`` false the routes are readied on the Runtime without
        a Core capability reconfigure. Resume uses this to make provided-tool
        routes available before recovering an in-flight turn (Core rejects
        reconfigure while a turn is running). Once recovery leaves Core idle,
        the restore of a root that left no turn adopts them with the rest of its
        configuration; otherwise ``_push_integration_capabilities`` publishes
        them then.

        With ``mcp_from_cache`` and a catalog configured to open from cache, MCP
        servers resolve from cached descriptors only and one without them is
        left pending for the caller to discover.
        """
        if self._mcp_catalog is not None and self._mcp_catalog.servers:
            logger.debug(
                "Initializing MCP integrations for %s (%d servers)",
                session.session_id,
                len(self._mcp_catalog.servers),
            )
            await session.reconfigure_mcp(
                self._mcp_catalog,
                force_remote_discovery=False,
                push_to_core=push_to_core,
                cached_only=mcp_from_cache and self._mcp_open_from_cache,
            )
            logger.debug("MCP integrations initialized for %s", session.session_id)
        authority = self._connector_authority
        if authority is not None:
            logger.debug(
                "Initializing connector integrations for %s (%d connectors)",
                session.session_id,
                len(authority.catalog.connectors),
            )
            await session.reconfigure_connectors(
                authority.catalog, authority.selection, push_to_core=push_to_core
            )
            logger.debug(
                "Connector integrations initialized for %s", session.session_id
            )

    async def _push_integration_capabilities(
        self, session: UnifiedHarnessSessionBackend
    ) -> None:
        """Publish the readied MCP and connector routes to an idle Core.

        Pairs with ``_initialize_integrations(push_to_core=False)`` after an
        in-flight turn has been recovered, so Core's advertised capabilities
        catch up to the routes the Runtime already dispatches.
        """
        if self._mcp_catalog is not None and self._mcp_catalog.servers:
            await session.push_mcp_capabilities()
        if self._connector_authority is not None:
            await session.push_connector_capabilities()

    def _subagents_for_session(
        self,
        adapter: LocalRuntimeAdapterConfig | None,
        *,
        config: RustHarnessConfig | None = None,
    ) -> ResolvedSubagentConfiguration | None:
        """The subagent configuration of a session whose own adapter config is
        ``adapter``, under ``config``: the host's, or the one a session not
        stored yet was created under. Its subagents work where it runs, with
        its folders, not in the host's last workspace. None when that config
        has subagents off, so a rebind then leaves a live session's children
        as they are.
        """
        if adapter is None:
            return None
        subagents = self._resolved_subagents()
        if (
            subagents.configuration is not None
            and adapter == subagents.adapter
            and (config is None or config == subagents.template)
        ):
            return subagents.configuration
        with self._subagent_configuration_lock:
            resolved_config = (
                config if config is not None else self._configured_runtime_config
            )
            inputs = self._subagent_inputs_locked()
        if resolved_config is None or not _subagents_enabled(resolved_config):
            return None
        return self._resolve_subagents(resolved_config, adapter, inputs)

    async def _initialize_subagents(
        self,
        session: UnifiedHarnessSessionBackend,
        plugins: SessionPluginBinding | None = None,
        *,
        end_left_turns: str | None = None,
    ) -> None:
        self._opening_parents[session.session_id] = session
        subagents = self._resolved_subagents()
        adapter = session.adapter_config or subagents.adapter
        await self._initialize_subagent_runtime(
            session._runtime_for_host(),
            self._subagents_for_session(adapter),
            adapter,
            plugins,
            end_left_turns=end_left_turns,
        )

    async def _initialize_subagent_runtime(
        self,
        runtime: DurableSessionRuntime,
        base: ResolvedSubagentConfiguration | None,
        adapter: LocalRuntimeAdapterConfig | None,
        plugins: SessionPluginBinding | None,
        *,
        end_left_turns: str | None = None,
    ) -> None:
        configured = _extend_subagent_bindings(base, adapter, plugins)
        if configured is None:
            return
        await self._open_subagent_controller(
            runtime, configured, base, adapter, end_left_turns=end_left_turns
        )

    async def _open_subagent_controller(
        self,
        runtime: DurableSessionRuntime,
        configured: ResolvedSubagentConfiguration,
        base: ResolvedSubagentConfiguration | None,
        adapter: LocalRuntimeAdapterConfig | None,
        *,
        end_left_turns: str | None = None,
    ) -> None:
        controller = await SubagentController.open(
            runtime=runtime,
            child_host=self,
            bindings=configured.bindings,
            policy_ceiling=configured.policy_ceiling,
            limits=configured.limits,
            rejected_agent_types=configured.rejected_agent_types,
            end_left_turns=end_left_turns,
        )
        if base is not None and adapter is not None:
            self._subagent_pins[controller] = (base, adapter)
        await controller.reconcile_actions(runtime.pending_action_ids)

    def _new_mcp_runtime(
        self,
        *,
        event_sink: MCPRuntimeEventSink | None = None,
        session_id: str | None = None,
    ) -> MCPRuntime | None:
        provider = self._mcp_authorization_provider
        if provider is None:
            return None
        config = self._resolved_subagents().template
        claimed_groups = frozenset(
            group.name
            for capability_set in (
                config.capabilities,
                *(plugin.capabilities for plugin in config.plugins),
            )
            for group in capability_set.tool_groups
        )
        return MCPRuntime(
            cache_root=self._mcp_cache_root,
            cache_policy=self._mcp_cache_policy,
            http_transport_policy=self._mcp_http_transport_policy,
            authorization_provider=provider,
            sampling_completion=self._mcp_sampling_completion,
            principal_scope=self._mcp_principal_scope,
            transport_factory=self._mcp_transport_factory,
            stdio_pool=self._stdio_pool(),
            stdio_client_info=self._mcp_stdio_client_info,
            event_sink=event_sink,
            claimed_groups=claimed_groups,
            discovery_flights=self._mcp_discovery_flights,
            session_id=session_id,
        )

    def _stdio_pool(self) -> MCPStdioPool:
        with self._mcp_stdio_pool_lock:
            if self._borrowed_mcp_stdio_pool is not None:
                return self._borrowed_mcp_stdio_pool
            if self._mcp_stdio_pool is None:
                if self._mcp_stdio_pool_policy is not None:
                    self._mcp_stdio_pool = MCPStdioPool(
                        self._mcp_transport_factory, policy=self._mcp_stdio_pool_policy
                    )
                else:
                    self._mcp_stdio_pool = MCPStdioPool(self._mcp_transport_factory)
            return self._mcp_stdio_pool

    def _retire_stdio_pool_if_stale_locked(
        self,
        transport_factory: MCPTransportFactory | None,
        policy: McpStdioPoolPolicy | None,
    ) -> None:
        """Stop handing out leases on a Host-owned pool built from a superseded factory or policy."""
        pool = self._mcp_stdio_pool
        if pool is None:
            return
        if (
            transport_factory is self._mcp_transport_factory
            and policy == self._mcp_stdio_pool_policy
        ):
            return
        self._retired_mcp_stdio_pools.append(pool)
        self._mcp_stdio_pool = None

    def _new_connector_runtime(
        self,
        *,
        event_sink: ConnectorRuntimeEventSink | None = None,
        session_id: str | None = None,
        metadata: ConnectorMetadataSource,
    ) -> ConnectorRuntime | None:
        """``metadata`` reads the Session's configuration at each call: the
        Session is built after its connector runtime, and can be reconfigured.
        """
        authority = self._connector_authority
        if authority is None:
            return None
        gateway_factory = authority.gateway_factory
        config = self._resolved_subagents().template
        claimed_groups = frozenset(
            group.name
            for capability_set in (
                config.capabilities,
                *(plugin.capabilities for plugin in config.plugins),
            )
            for group in capability_set.tool_groups
        )
        return ConnectorRuntime(
            gateway_factory(metadata),
            event_sink=event_sink,
            claimed_groups=claimed_groups,
            session_id=session_id,
        )

    def _resolved_plugin_store(self) -> PluginPackageStore:
        expected_root = (self._storage_root.expanduser() / "plugins").resolve(
            strict=False
        )
        if (
            self._plugin_store is not None
            and self._plugin_store.root.expanduser().resolve(strict=False)
            == expected_root
        ):
            return self._plugin_store
        store = PluginPackageStore(self._storage_root, policy=self._plugin_store_policy)
        self._plugin_store = store
        return store

    def _plugin_binder(self) -> SessionPluginBinder | None:
        provider = self._plugin_provider
        if provider is None:
            return None
        return SessionPluginBinder(provider, self._resolved_plugin_store())

    async def _pin_plugins(self, session_id: str) -> SessionPluginBinding:
        """Create path: pin what the caller requested, or bind nothing at all."""
        binder = self._plugin_binder()
        if binder is None:
            return empty_plugin_binding()
        return await binder.create(self._requested_plugins, session_id=session_id)

    async def _restore_plugins(
        self,
        session_id: str,
        lock: PluginLockV1,
        *,
        provider: SessionPluginProvider | None,
    ) -> SessionPluginBinding:
        """Restore path: rebuild the recorded pin, whatever is installed now.

        A lock naming packages with no provider is a dead session rather than a
        silently plugin-less one, because the recorded transcript was produced
        with tools this process cannot offer.
        """
        if provider is None:
            if not lock.plugins:
                return empty_plugin_binding()
            raise PluginRestoreError([
                PluginRestoreDiagnostic(
                    code=PluginRestoreDiagnosticCode.LOCK_INVALID,
                    plugin_name=entry.name,
                    content_digest=entry.content_digest,
                    message="the session pinned plugins but has no plugin provider",
                )
                for entry in lock.plugins
            ])
        binder = SessionPluginBinder(provider, self._resolved_plugin_store())
        return await binder.restore(lock, session_id=session_id)

    def _read_plugin_info(
        self, session_id: str
    ) -> Callable[[], Awaitable[PluginInfo]] | None:
        """The read half of the seam, bound to one session.

        A binder is built per call for the same reason ``_release_plugins``
        builds one: the provider and the storage root are Host state that a
        long-lived closure would pin to whatever they were at bind time.
        """
        binder = self._plugin_binder()
        if binder is None:
            return None
        return lambda: binder.info(session_id=session_id)

    def _release_plugins(self, session_id: str) -> Callable[[], Awaitable[None]] | None:
        binder = self._plugin_binder()
        if binder is None:
            return None
        return lambda: binder.release(session_id=session_id)

    async def _release_bound_plugins(self, session_id: str) -> None:
        """Release a set that bound but never reached a session to own it."""
        if release := self._release_plugins(session_id):
            await release()

    async def _rebind_recorded_plugins(
        self,
        session_id: str,
        lock: PluginLockV1,
        *,
        provider: SessionPluginProvider | None,
        bounded_release: bool = True,
    ) -> None:
        """Undo a re-pin that bound its new set but failed to record it."""
        if provider is None:
            return
        binder = SessionPluginBinder(
            provider, self._resolved_plugin_store(), bounded_release=bounded_release
        )
        try:
            await binder.restore(lock, session_id=session_id)
        except Exception:
            logger.warning(
                "Plugin re-pin rollback failed; the session is left without a bound plugin set",
                extra={
                    "harness_backend": "unified",
                    "session_id": session_id,
                    "plugin_count": len(lock.plugins),
                },
                exc_info=True,
            )

    def _fork_source(self, session_id: str) -> StoredSession:
        """The stored session, its journal replayed into the Core checkpoint
        when it is a log.

        A log session keeps the records since its last checkpoint, and this
        build may not write it, so a fork takes the folded checkpoint from a
        Core restored here instead of from a folded store.
        """
        stored = self._store(session_id).load()
        if not stored.is_log:
            return stored
        # Nothing here can settle a turn the newer build left running, so the
        # fork ends before it; a checkpoint taken mid-turn leaves nothing to
        # fork from.
        settled = stored.settled_prefix()
        if settled is None:
            raise HarnessStoreRequiresNewerWriterError(session_id)
        stored = settled
        if stored.journal:
            config = self._runtime_config(
                stored.manifest.session_id,
                stored.runtime_state.session_metadata.hook_bindings,
            )
            core = stored.restore_core(config)
            try:
                checkpoint = cast(JsonObject, json.loads(core.checkpoint()))
            finally:
                core.close()
            stored = dataclass_replace(stored, checkpoint=checkpoint, journal=())
        # Settled up to the processes the newer build still runs, which a fork
        # never takes over.
        manifest = stored.manifest.model_copy(update={"execution_state": "quiescent"})
        return dataclass_replace(stored, manifest=manifest)

    def _preflight_restore(
        self,
        store: UnifiedSessionStore,
        stored: StoredSession,
        plugins: SessionPluginBinding | None = None,
    ) -> _ProvenRestore:
        """Prove the generation opens, repairing it to the last point that does.

        A divergent record cannot be replayed by any later process, so failing
        here strands the session for good. Recovering the verified prefix keeps
        the conversation and leaves the interrupted work for ``recover`` to
        settle, which is what a crash mid-turn already means.

        The caller owns the returned Core: it binds it or discards it.
        """
        config = self._runtime_config(
            stored.manifest.session_id,
            stored.runtime_state.session_metadata.hook_bindings,
            plugins=plugins,
        )
        try:
            core, transitions = stored.restore_core_with_transitions(config)
            return _ProvenRestore(stored, config, core, transitions)
        except HarnessReplayDivergenceError as divergence:
            sequence = (divergence.details or {}).get("sequence")
            if not isinstance(sequence, int):
                raise
            logger.warning(
                "Unified session recovered a diverged journal",
                extra={
                    "harness_backend": "unified",
                    "session_id": stored.manifest.session_id,
                    "store_format": "mistral.vibe.unified-session-store/v1",
                    "divergent_sequence": sequence,
                    "divergence": (divergence.details or {}).get("divergence"),
                    "discarded_records": sum(
                        1 for record in stored.journal if record.sequence >= sequence
                    ),
                },
            )
            store.repair_diverged_generation(config, sequence)
            repaired = store.load()
            # The discarded tail may have relocated the session's hook bindings.
            config = self._runtime_config(
                repaired.manifest.session_id,
                repaired.runtime_state.session_metadata.hook_bindings,
                plugins=plugins,
            )
            core, transitions = repaired.restore_core_with_transitions(config)
            return _ProvenRestore(repaired, config, core, transitions)

    def _schedule_orphan_diagnostic(self, parent_state: RuntimeStateV3) -> None:
        if self._closed:
            return
        parent_session_id = parent_state.session_id
        current = self._orphan_diagnostic_tasks.get(parent_session_id)
        if current is not None and not current.done():
            return
        task = asyncio.create_task(
            self._run_orphan_diagnostic(
                parent_session_id,
                frozenset(
                    _tree_child_session_ids(
                        parent_state, self._session_root(parent_session_id)
                    )
                ),
            ),
            name=f"subagent-orphan-diagnostic:{parent_session_id}",
        )
        self._orphan_diagnostic_tasks[parent_session_id] = task
        task.add_done_callback(
            lambda completed: self._orphan_diagnostic_finished(
                parent_session_id, completed
            )
        )

    async def _run_orphan_diagnostic(
        self, parent_session_id: str, referenced_child_session_ids: frozenset[str]
    ) -> None:
        orphan_count = await self._report_orphan_children(
            parent_session_id, referenced_child_session_ids
        )
        if orphan_count:
            logger.warning(
                "Unified subagent orphans detected",
                extra={"harness_backend": "unified", "orphan_count": orphan_count},
            )

    def _orphan_diagnostic_finished(
        self, parent_session_id: str, task: asyncio.Task[None]
    ) -> None:
        if self._orphan_diagnostic_tasks.get(parent_session_id) is task:
            del self._orphan_diagnostic_tasks[parent_session_id]
        if task.cancelled():
            return
        try:
            task.result()
        except Exception:
            logger.warning(
                "Unified subagent orphan diagnostic failed",
                extra={"harness_backend": "unified", "session_id": parent_session_id},
                exc_info=True,
            )

    async def _report_orphan_children(
        self, parent_session_id: str, referenced_child_session_ids: frozenset[str]
    ) -> int:
        # A diagnostic: what the catalogue recorded is enough, and a sweep per
        # restored root would compete with the restores themselves.
        entries = await asyncio.to_thread(self._session_catalog().recorded_entries)
        orphan_count = 0
        for entry in entries:
            if entry.session_id in referenced_child_session_ids:
                continue
            identity = entry.identity
            if (
                isinstance(identity, SubagentSessionIdentity)
                and identity.parent_session_id == parent_session_id
            ):
                add_subagent_orphan_detected()
                orphan_count += 1
        return orphan_count

    async def _acquire_session_lease(self, session_id: str) -> SessionLease:
        """Acquire a lease without racing an output-maintenance pass."""
        lease = SessionLease(self._storage_root, session_id)
        try:
            return await asyncio.to_thread(lease.acquire)
        except HarnessSessionBusyError as busy:
            cleanup_lease = SessionLease(self._storage_root, "process-output-cleanup")
            while True:
                try:
                    await asyncio.to_thread(cleanup_lease.acquire)
                    break
                except HarnessSessionBusyError:
                    await asyncio.sleep(_LEASE_RETRY_DELAY_SECONDS)
            try:
                try:
                    return await asyncio.to_thread(lease.acquire)
                except HarnessSessionBusyError:
                    raise busy from None
            finally:
                await asyncio.to_thread(cleanup_lease.release)

    def _capabilities_with_hooks(
        self,
        hook_bindings: Sequence[RustHarnessHookBinding],
        *,
        config: RustHarnessConfig | None = None,
    ) -> RustHarnessCapabilitySet:
        """Configured capabilities plus session hook bindings, without connectors/MCP.

        This is the base for dynamic capability reconfiguration: connector/MCP tool groups
        are added by ``_merge_integration_capabilities`` on top, so folding them in here as
        well would double-register a group. Hook bindings, by contrast, must persist across
        a reconfigure, so they belong in the base.
        """
        base = (config or self._resolved_subagents().template).capabilities
        if not hook_bindings:
            return base
        return base.model_copy(
            update={"hook_bindings": [*base.hook_bindings, *hook_bindings]}, deep=True
        )

    @staticmethod
    def _session_subagents(
        subagents: _SubagentSnapshot, plugins: SessionPluginBinding | None
    ) -> ResolvedSubagentConfiguration | None:
        # Host-wide, for a session not opened yet or with no pin: an open
        # session's own resolution is ``_subagents_for_session``.
        # The ceiling stays Host-global; only the table is per session, because a
        # restored session replays its own lock rather than the current request.
        return _extend_subagent_bindings(
            subagents.configuration, subagents.adapter, plugins
        )

    def _reloaded_subagents(
        self, session: UnifiedHarnessSessionBackend, plugins: SessionPluginBinding
    ) -> ResolvedSubagentConfiguration | None:
        runtime = session._runtime
        controller = runtime._subagent_controller if runtime is not None else None
        pinned = self._subagent_pins.get(controller) if controller is not None else None
        if pinned is None:
            return self._session_subagents(self._resolved_subagents(), plugins)
        base, adapter = pinned
        return _extend_subagent_bindings(base, adapter, plugins)

    def _runtime_config(
        self,
        session_id: str,
        hook_bindings: Sequence[RustHarnessHookBinding] = (),
        *,
        plugins: SessionPluginBinding | None = None,
        config: RustHarnessConfig | None = None,
    ) -> RustHarnessConfig:
        definitions = plugins.definitions if plugins is not None else ()
        subagents = self._resolved_subagents()
        template = config or subagents.template
        config = template.model_copy(
            update={"task_id": session_id, "plugins": list(definitions)}
            if definitions
            else {"task_id": session_id},
            deep=True,
        )
        capabilities = self._capabilities_with_hooks(hook_bindings, config=template)
        authority = self._connector_authority
        if authority is not None:
            claimed_groups = frozenset(
                group.name
                for capability_set in (
                    capabilities,
                    *(plugin.capabilities for plugin in config.plugins),
                )
                for group in capability_set.tool_groups
            )
            connector_snapshot = plan_connector_snapshot(
                authority.catalog, authority.selection, claimed_groups=claimed_groups
            )
            capabilities = _merge_integration_capabilities(
                capabilities, mcp_snapshot=None, connector_snapshot=connector_snapshot
            )
        config = config.model_copy(update={"capabilities": capabilities}, deep=True)
        configured = self._session_subagents(subagents, plugins)
        return advertise_bound_agent_types(
            config, configured.bindings if configured is not None else {}
        )

    def _adapter_config(self) -> LocalRuntimeAdapterConfig | None:
        return self._adapter_config_template

    def _bind_loop(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not loop:
            raise RuntimeError(
                "The Unified Harness Host cannot move between event loops"
            )
        self._loop = loop
        self._request_process_output_cleanup()

    def _new_process_manager(
        self,
        store: UnifiedSessionStore,
        adapter_config: LocalRuntimeAdapterConfig | None,
        terminal_callback: Callable[[ProcessTerminalSnapshot], None],
    ) -> SessionProcessManager | None:
        if (
            adapter_config is None
            or adapter_config.process_authority == "disabled"
            or self._resolved_subagents().template.settings.tools.background_processes.mode
            != "enabled"
        ):
            return None
        if self._loop is None:
            raise RuntimeError("The Unified Harness Host has no event loop")
        if adapter_config.sandbox is not None:
            from mistralai_vibe_local_harness.vibe._processes._sandbox import (
                SandboxTerminalBackend,
            )

            backend: TerminalBackend = SandboxTerminalBackend(
                adapter_config.sandbox, session_id=store.session_id, loop=self._loop
            )
        elif adapter_config.command_environment == "unix":
            from mistralai_vibe_local_harness.vibe._processes._posix import (
                PosixTerminalBackend,
            )

            backend = PosixTerminalBackend()
        elif adapter_config.command_environment in {"git_bash", "powershell"}:
            from mistralai_vibe_local_harness.vibe._processes._windows import (
                WindowsTerminalBackend,
            )

            backend = cast(
                TerminalBackend,
                WindowsTerminalBackend(adapter_config.command_environment),
            )
        else:
            raise ValueError(
                "host-shell process authority requires a native shell profile"
            )
        return SessionProcessManager(
            session_root=store.session_root,
            backend=backend,
            terminal_callback=terminal_callback,
            loop=self._loop,
        )

    def _session_root(self, session_id: str) -> Path:
        return _resolved_session_root(self._storage_root, session_id)

    def _attachments_root(self, session_id: str) -> Path:
        return self._session_root(session_id) / "attachments"

    def _list(  # noqa: PLR0913 - every filter of the public listing
        self,
        limit: int,
        cursor: str | None,
        cwd: str | None,
        root_session_id: str | None,
        parent_session_id: str | None,
        ephemeral_session_ids: frozenset[str],
        live_sessions: Mapping[str, _LiveListing],
        session_ids: Sequence[str] | None = None,
        interrupted: bool = False,
        owner: JsonValue = None,
        *,
        unheld_owned: bool = False,
        resuming_owner: JsonValue = None,
        resuming_session_ids: Collection[str] | None = None,
    ) -> HarnessSessionListResult:
        if limit < 1:
            raise ValueError("session list limit must be positive")
        rows, held = _live_listed_rows(live_sessions, session_ids)
        # An unsaved session lists before anything is stored.
        if not rows and not (self._storage_root / "unified").exists():
            return HarnessSessionListResult(items=(), continue_session_id=None)
        catalog = self._session_catalog()
        entries = (
            catalog.entries(
                held,
                with_subagents=parent_session_id is not None or interrupted,
                reuse_within=(
                    _FIRST_PAGE_REUSE_SECONDS
                    if cursor is None
                    else _LISTING_REUSE_SECONDS
                ),
                reuse_after_finish=None if cursor is None else _LISTING_REUSE_SECONDS,
                answer_from_last_within=(
                    None if interrupted else _ANSWER_FROM_LAST_SWEEP_SECONDS
                ),
            )
            if session_ids is None
            else catalog.entries_for(session_ids, held)
        )
        left: dict[str, set[str]] = {
            "open": {
                session_id
                for session_id, live in live_sessions.items()
                if interrupted and live.holds_left_turn
            },
            "exhausted": set(),
        }
        stamped = self._owner_stamps({
            session_id: live.unsaved_owner
            for session_id, live in live_sessions.items()
            if live.unsaved_metadata is not None
        })
        read_only: set[str] = set()
        for entry in entries:
            session_id = entry.session_id
            if session_id in ephemeral_session_ids:
                continue
            if entry.key.is_log:
                read_only.add(session_id)
            # Prefer this process's live projection; otherwise settle a mid-turn
            # row only when no process holds the lease (``_list`` runs in a thread).
            live = live_sessions.get(session_id)
            if live is not None:
                public = live.session
            else:
                public = entry.session
                if isinstance(
                    public.status, RunningSessionStatus | BlockedSessionStatus
                ) and not session_is_live(self._storage_root, session_id):
                    public = self._settle_or_preserve_listed_row(
                        entry,
                        public,
                        stamped,
                        left,
                        interrupted=interrupted,
                        owner=owner,
                        resuming_owner=resuming_owner,
                        resuming_session_ids=resuming_session_ids,
                        read_only=session_id in read_only,
                    )
            rows.append((public, entry.metadata, entry.identity))
        if interrupted:
            rows = _interrupted_roots(
                rows, left["open"], left["exhausted"], live_sessions
            )
        rows = _listed_to(rows, owner, stamped, interrupted=interrupted or unheld_owned)
        rows = self._unheld(rows, live_sessions) if unheld_owned else rows
        stored_sessions: list[tuple[int, str, PublicSession, SessionMetadataV1]] = []
        for public, metadata, identity in rows:
            if parent_session_id is None and isinstance(
                identity, SubagentSessionIdentity
            ):
                continue
            if cwd is not None and cwd not in {metadata.cwd, metadata.origin_cwd}:
                continue
            if (
                root_session_id is not None
                and metadata.root_session_id != root_session_id
            ):
                continue
            if (
                parent_session_id is not None
                and metadata.parent_session_id != parent_session_id
            ):
                continue
            stored_sessions.append((public.updated_at, public.id, public, metadata))
        stored_sessions.sort(key=lambda item: (item[0], item[1]), reverse=True)
        start = 0
        if cursor is not None:
            start = next(
                (
                    index + 1
                    for index, (
                        _updated_at,
                        session_id,
                        _public,
                        _metadata,
                    ) in enumerate(stored_sessions)
                    if session_id == cursor
                ),
                len(stored_sessions),
            )
        page = stored_sessions[start : start + limit]
        next_cursor = page[-1][1] if start + limit < len(stored_sessions) else None
        previous_start = max(0, start - limit)
        previous_cursor = (
            stored_sessions[previous_start - 1][1] if previous_start > 0 else None
        )
        return HarnessSessionListResult(
            items=tuple(
                HarnessSessionListItem(
                    session=item[2],
                    cwd=item[3].cwd,
                    origin_cwd=item[3].origin_cwd,
                    started_by_session_id=item[3].started_by_session_id,
                    active_model=item[3].pin(SessionPin.ACTIVE_MODEL),
                    reasoning_effort=item[3].pin(SessionPin.REASONING_EFFORT),
                    read_only_reason=(
                        STORE_REQUIRES_NEWER_WRITER if item[1] in read_only else None
                    ),
                )
                for item in page
            ),
            # A session this build only reads cannot be continued here.
            continue_session_id=next(
                (item[1] for item in stored_sessions if item[1] not in read_only), None
            ),
            next_cursor=next_cursor,
            previous_cursor=previous_cursor,
        )

    def _unheld(
        self, rows: list[_ListedRow], live_sessions: Mapping[str, _LiveListing]
    ) -> list[_ListedRow]:
        return [
            row
            for row in rows
            if row[0].id not in live_sessions
            and not session_is_live(self._storage_root, row[0].id)
        ]

    def _owner_stamps(
        self, unsaved_owners: Mapping[str, JsonValue]
    ) -> Callable[[str], JsonValue]:
        """The owner stamped on a root, read at most once for the life of the
        returned function: one listing. ``unsaved_owners`` holds the owner of
        every open session not saved yet that accepted a turn; only root ids
        are ever looked up.
        """
        owners: dict[str, JsonValue] = dict(unsaved_owners)

        def stamped(root_id: str) -> JsonValue:
            if root_id not in owners:
                owners[root_id] = read_owner(self._session_root(root_id))
            return owners[root_id]

        return stamped

    def _settle_or_preserve_listed_row(
        self,
        entry: SessionCatalogEntryV1,
        public: PublicSession,
        stamped: Callable[[str], JsonValue],
        left: dict[str, set[str]],
        *,
        interrupted: bool,
        owner: JsonValue,
        resuming_owner: JsonValue,
        resuming_session_ids: Collection[str] | None,
        read_only: bool = False,
    ) -> PublicSession:
        status = public.status
        assert isinstance(status, RunningSessionStatus | BlockedSessionStatus)
        if read_only:
            return public.model_copy(update={"status": IdleSessionStatus()})
        session_id = entry.session_id
        root_session_id = entry.metadata.root_session_id or session_id
        if (
            interrupted
            and _offers_left_turns(owner, stamped(root_session_id))
            and (work := self._left_work(session_id, entry.identity))
        ):
            left[work].add(session_id)
        # Skip ``_left_work`` / ``_runs_child`` here so ``session/list`` never
        # does a full store load; ``recovery_exhausted`` only reads the sidecar
        # if present.
        preserving = (
            not interrupted
            and status.active_turn_id is not None
            and (
                (
                    resuming_session_ids is not None
                    and (
                        session_id in resuming_session_ids
                        or root_session_id in resuming_session_ids
                    )
                )
                or (
                    resuming_session_ids is None
                    and resuming_owner is not None
                    and _offers_left_turns(resuming_owner, stamped(root_session_id))
                )
            )
            and not recovery_exhausted(
                self._session_root(session_id), status.active_turn_id
            )
        )
        next_status = (
            RunningSessionStatus(active_turn_id=status.active_turn_id)
            if preserving
            else IdleSessionStatus()
        )
        return public.model_copy(update={"status": next_status})

    def _left_work(
        self, session_id: str, identity: SessionIdentity
    ) -> Literal["open", "exhausted"] | None:
        """Whether a stopped process left this session's turn running, which a
        resume carries on (``open``), or whose recovery was already started too
        often without the turn settling (``exhausted``).

        A child's turn counts only while its parent still runs it: a parent
        that reported the child lost will never carry it on.
        """
        store = self._read_store(session_id)
        try:
            stored = store.load()
        except Exception:
            logger.warning(
                "Could not read a session left mid-turn",
                extra={"session_id": session_id},
                exc_info=True,
            )
            return None
        turn_id = interrupted_turn_id(stored)
        if turn_id is None:
            return None
        if isinstance(identity, SubagentSessionIdentity) and not self._runs_child(
            identity.parent_session_id, session_id
        ):
            return None
        if not recovery_exhausted(store.session_root, turn_id):
            return "open"
        logger.warning(
            "Not offering a turn whose recovery keeps failing for resume",
            extra={"session_id": session_id, "turn_id": turn_id},
        )
        return "exhausted"

    def _left_turn_exhausted(self, root_session_id: str, root: StoredSession) -> bool:
        """Whether the root's tree holds a left turn whose recovery was already
        started too often, as a listing of left turns finds it.
        """
        tree = [(root_session_id, root)]
        while tree:
            session_id, stored = tree.pop()
            turn_id = interrupted_turn_id(stored)
            if turn_id is not None and recovery_exhausted(
                self._session_root(session_id), turn_id
            ):
                return True
            subagents = stored.runtime_state.subagents
            children = subagents.children.values() if subagents is not None else ()
            for child in children:
                if not isinstance(child.state, RunningChild):
                    continue
                child_id = child.child_session_id
                try:
                    tree.append((child_id, self._read_store(child_id).load()))
                except Exception:
                    logger.warning(
                        "Could not read a subagent left mid-turn",
                        extra={"session_id": child_id},
                        exc_info=True,
                    )
        return False

    def _runs_child(self, parent_session_id: str, child_session_id: str) -> bool:
        try:
            parent = self._read_store(parent_session_id).load()
        except Exception:
            logger.warning(
                "Could not read the parent of a subagent left mid-turn",
                extra={"session_id": parent_session_id},
                exc_info=True,
            )
            return False
        subagents = parent.runtime_state.subagents
        return any(
            child.child_session_id == child_session_id
            and isinstance(child.state, RunningChild)
            for child in (subagents.children.values() if subagents is not None else ())
        )

    def _resolve_unified_session_id(self, requested: str) -> str | None:
        unified_root = self._storage_root / "unified"
        exact = unified_root / requested
        if (exact / "CURRENT").is_file():
            return requested
        if not unified_root.exists() or len(requested) > _SHORT_SESSION_ID_LENGTH:
            return None
        # Clients print the last characters, random in a UUIDv7; older ones printed the first.
        matches = sorted(
            path.name
            for path in unified_root.iterdir()
            if path.is_dir()
            and requested
            in {
                path.name[:_SHORT_SESSION_ID_LENGTH],
                path.name[-_SHORT_SESSION_ID_LENGTH:],
            }
            and (path / "CURRENT").is_file()
        )
        if len(matches) > 1:
            raise ValueError(f"Unified session ID is ambiguous: {requested}")
        return matches[0] if matches else None

    def _resolve_legacy_import_id(self, source_session_id: str) -> str | None:
        matches: list[tuple[str, str]] = []
        for entry in self._session_catalog().entries():
            provenance = entry.import_provenance
            if (
                provenance is not None
                and isinstance(provenance.source, LegacyInteropSourceV1)
                and provenance.source.session_id == source_session_id
            ):
                matches.append((provenance.imported_at, entry.session_id))
        return min(matches)[1] if matches else None

    def _resolve_external_import_id(
        self, harness: str, source_session_id: str
    ) -> str | None:
        matches: list[tuple[int, str]] = []
        for entry in self._session_catalog().entries():
            external_import = entry.metadata.external_import
            if (
                external_import is not None
                and external_import.harness == harness
                and external_import.session_id == source_session_id
            ):
                matches.append((entry.session.created_at, entry.session_id))
        return min(matches)[1] if matches else None

    def _leased_store(
        self, session_id: str, lease: SessionLease
    ) -> UnifiedSessionStore:
        return self._store(
            session_id,
            lease=lease,
            on_cached=self._session_catalog().listing_summary_writer(session_id),
        )

    def _store(
        self,
        session_id: str,
        *,
        lease: SessionLease | None = None,
        on_cached: Callable[[HeldGeneration], None] | None = None,
    ) -> UnifiedSessionStore:
        return UnifiedSessionStore(
            self._storage_root,
            session_id,
            lease=lease,
            on_cached=on_cached,
            history_policy=self._history_policy,
        )

    def _session_catalog(self) -> UnifiedSessionCatalog:
        return UnifiedSessionCatalog(self._storage_root, self._catalog_cache)

    async def _catalog_entry(self, session_id: str) -> SessionCatalogEntryV1 | None:
        store = self._read_store(session_id)
        retirements = self._read_stores.retirements
        entry = await asyncio.to_thread(
            self._session_catalog().entry, session_id, store
        )
        if store.last_load_bytes:
            self._admit_read_store(store, since=retirements)
        return entry

    @staticmethod
    def _importable_history(
        stored: StoredSession,
        operation: Literal["rewind", "fork", "summarize"],
        *,
        besides_running_processes: bool = False,
    ) -> list[InteropHistoryMessageV1]:
        unsettled = stored.runtime_state.unsettled_work(
            besides_running_processes=besides_running_processes
        )
        if not unsettled and not _journal_preserves_interop_history(stored.journal):
            unsettled = ("recent changes to the session are still being saved",)
        history = stored.interop_history
        if unsettled or history is None:
            raise ValueError(_unsettled_session_message(operation, unsettled))
        return history

    async def _register(
        self, session: UnifiedHarnessSessionBackend
    ) -> UnifiedHarnessSessionBackend:
        async with self._registry_lock:
            previous = self._sessions.get(session.session_id)
            if previous is not None and previous.session is not session:
                raise RuntimeError(
                    f"session is already registered: {session.session_id}"
                )
            self._sessions[session.session_id] = _LoadedSessionEntry(
                session=session, attachments=1
            )
            self._opening_parents.pop(session.session_id, None)
            self._session_catalog().register_open(
                session.session_id, session._held_generation_for_host
            )
        session._configure_work_state_callback(self._session_work_state_changed)
        if not session.ephemeral:
            self._connect_child_events(session)
            identity = session._runtime_for_host().identity
            if not isinstance(identity, SubagentSessionIdentity):
                for entry in self._open_entries():
                    candidate = entry.session
                    if candidate.ephemeral:
                        continue
                    candidate_identity = candidate._runtime_for_host().identity
                    if (
                        isinstance(candidate_identity, SubagentSessionIdentity)
                        and candidate_identity.parent_session_id == session.session_id
                    ):
                        self._connect_child_events(candidate)
        return self._attachment(session)

    def _declared_client_tools(
        self, session_id: str
    ) -> tuple[RustToolGroupDefinition, ...] | None:
        """The tools a loaded Session declares now, for its subagents to take."""
        session = self._live_session(session_id) or self._opening_parents.get(
            session_id
        )
        return session.client_tools.groups if session is not None else None

    def _connect_child_events(self, child: UnifiedHarnessSessionBackend) -> None:
        if child.ephemeral:
            return
        identity = child._runtime_for_host().identity
        if not isinstance(identity, SubagentSessionIdentity):
            return
        parent = self._live_session(identity.parent_session_id)
        if parent is None:
            return
        observer_id = f"parent:{identity.parent_session_id}"
        snapshot = child.observe_events(
            observer_id,
            lambda event: parent.publish_child_event(identity.session_id, event),
        )
        parent.publish_child_registration(identity.session_id, snapshot)
        child._publish_held_notices()

    async def _attach_live_session(
        self, session_id: str
    ) -> UnifiedHarnessSessionBackend | None:
        while True:
            async with self._registry_lock:
                self._guard_open()
                entry = self._sessions.get(session_id)
                if entry is None:
                    return None
                if entry.state == "open":
                    entry.attachments += 1
                    entry.close_requested = False
                    return self._attachment(entry.session)
                closed = entry.closed
            await closed.wait()

    async def _claim_session_load(
        self, session_id: str
    ) -> tuple[bool, _LoadingSession]:
        identity = self._bind_identity()
        while True:
            async with self._registry_lock:
                maintenance = self._maintenance_sessions.get(session_id)
                if maintenance is None:
                    existing = self._loading_sessions.get(session_id)
                    if existing is not None:
                        if existing.identity != identity:
                            raise RuntimeError(
                                f"session is already loading with different settings: {session_id}"
                            )
                        return False, existing
                    load = _LoadingSession(
                        identity, asyncio.get_running_loop().create_future()
                    )
                    self._loading_sessions[session_id] = load
                    return True, load
            await maintenance.wait()

    async def _finish_session_load(
        self,
        session_id: str,
        *,
        loaded_session_id: str | None = None,
        error: BaseException | None = None,
    ) -> None:
        async with self._registry_lock:
            load = self._loading_sessions.pop(session_id, None)
            if load is not None and not load.completed.done():
                load.completed.set_result((loaded_session_id, error))

    def _bind_identity(self) -> tuple[object, ...]:
        return (
            self._resolved_subagents().template.model_dump_json(exclude_none=False),
            tuple(
                plugin.model_dump_json(exclude_none=False)
                for plugin in self._requested_plugins
            ),
            self._adapter_config_template,
            id(self._legacy_source_loader),
            id(self._legacy_source_resolver),
        )

    def _live_session(self, session_id: str) -> UnifiedHarnessSessionBackend | None:
        entry = self._sessions.get(session_id)
        return entry.session if entry is not None and entry.state == "open" else None

    def _open_entries(self) -> tuple[_LoadedSessionEntry, ...]:
        # Skips closing and evicting entries: their Runtime may already be gone.
        return tuple(
            entry for entry in self._sessions.values() if entry.state == "open"
        )

    def _require_live_child(
        self, child: ChildSessionHandle
    ) -> UnifiedHarnessSessionBackend:
        session = self._live_session(child.session_id)
        if session is None:
            raise KeyError(f"child Session is not loaded: {child.session_id}")
        return session

    def _live_session_ids(self) -> frozenset[str]:
        return frozenset(self._sessions)

    def _ephemeral_session_ids(self) -> frozenset[str]:
        return frozenset(
            session_id
            for session_id, entry in self._sessions.items()
            if entry.session.ephemeral
        )

    def _live_listings(self) -> dict[str, _LiveListing]:
        listings: dict[str, _LiveListing] = {}
        for entry in self._open_entries():
            session_id = entry.session.session_id
            unsaved = entry.session._unsaved_listing_metadata()
            if entry.session.ephemeral and unsaved is None:
                continue
            session, runtime = entry.session._listing_for_host()
            listings[session_id] = _LiveListing(
                session=session,
                runtime=runtime,
                holds_left_turn=entry.session._holds_left_turn,
                unsaved_metadata=unsaved,
                unsaved_owner=self._owners.get(session_id),
            )
        return listings

    def _attachment(
        self, session: UnifiedHarnessSessionBackend
    ) -> UnifiedHarnessSessionBackend:
        return cast(
            UnifiedHarnessSessionBackend,
            _SessionAttachment(
                session, self._detach_session, self._close_attached_session
            ),
        )

    async def _detach_session(
        self, session: UnifiedHarnessSessionBackend, *, close_requested: bool = False
    ) -> None:
        async with self._registry_lock:
            entry = self._sessions.get(session.session_id)
            if entry is None or entry.session is not session or entry.state != "open":
                return
            if entry.attachments <= 0:
                raise RuntimeError("session attachment count is already zero")
            entry.attachments -= 1
            if close_requested and not entry.attachments:
                entry.close_requested = True
        await self._evict_if_idle(session.session_id, propagate=True)

    async def _close_attached_session(
        self, session: UnifiedHarnessSessionBackend
    ) -> None:
        await self._detach_session(session, close_requested=True)

    async def _close_session(self, session: UnifiedHarnessSessionBackend) -> None:
        """Close a Session once and retire its Host registry entry."""
        self._owners.pop(session.session_id, None)
        self._held_plugins.pop(session.session_id, None)
        async with self._registry_lock:
            entry = self._sessions.get(session.session_id)
            if entry is None:
                owner = True
                closed = None
            elif entry.session is not session:
                raise RuntimeError(
                    f"session registration changed: {session.session_id}"
                )
            elif entry.state == "open":
                entry.state = "closing"
                owner = True
                closed = entry.closed
            else:
                owner = False
                closed = entry.closed
        if not owner:
            assert closed is not None
            await closed.wait()
            return
        try:
            load_closed = _closed_session_loader(session)
            await session.shutdown()
            await self._remember_closed(session.session_id, load_closed)
        finally:
            if closed is not None:
                async with self._registry_lock:
                    if self._sessions.get(session.session_id) is entry:
                        del self._sessions[session.session_id]
                        self._unregister_open(session)
                    closed.set()

    def _unregister_open(self, session: UnifiedHarnessSessionBackend) -> None:
        self._session_catalog().unregister_open(
            session.session_id, session._held_generation_for_host
        )

    async def _flush_summary_writes(self) -> None:
        try:
            await asyncio.to_thread(self._session_catalog().flush_summary_writes)
        except Exception:
            logger.debug("Could not flush session listing summaries", exc_info=True)

    async def _remember_closed(
        self, session_id: str, load: Callable[[], StoredSession] | None
    ) -> None:
        """Keep a closed session's catalogue entry from its store's memory,
        so the next listing, in this process or after a restart, loads none.
        """
        if load is None:
            return
        try:
            await asyncio.to_thread(
                self._session_catalog().remember_closed, session_id, load
            )
        except Exception:
            logger.debug(
                "Could not keep a closed session's catalogue entry",
                extra={"session_id": session_id},
                exc_info=True,
            )

    async def _session_work_state_changed(self, session_id: str) -> None:
        self._request_process_output_cleanup()
        try:
            await self._evict_if_idle(session_id, propagate=False)
        except BaseException:
            logger.warning(
                "Unified session eviction failed",
                extra={"harness_backend": "unified", "session_id": session_id},
            )

    async def _evict_if_idle(self, session_id: str, *, propagate: bool) -> None:
        async with self._registry_lock:
            entry = self._sessions.get(session_id)
            if (
                entry is None
                or entry.state != "open"
                or entry.attachments
                or entry.maintenance_pins
            ):
                return
            if entry.session.has_active_work and not entry.close_requested:
                return
            entry.state = "evicting"
        self._held_plugins.pop(session_id, None)
        error: BaseException | None = None
        try:
            load_closed = _closed_session_loader(entry.session)
            await entry.session.shutdown()
            await self._remember_closed(session_id, load_closed)
        except BaseException as exc:
            error = exc
        finally:
            async with self._registry_lock:
                if self._sessions.get(session_id) is entry:
                    del self._sessions[session_id]
                    self._unregister_open(entry.session)
                entry.closed.set()
        self._request_process_output_cleanup()
        if error is not None and propagate:
            raise error

    async def _wait_for_maintenance(self, session_id: str) -> None:
        while True:
            async with self._registry_lock:
                maintenance = self._maintenance_sessions.get(session_id)
            if maintenance is None:
                return
            await maintenance.wait()

    def _request_process_output_cleanup(self) -> None:
        if self._closed or self._loop is None:
            return
        self._cleanup_requested = True
        if self._cleanup_task is None or self._cleanup_task.done():
            self._cleanup_task = asyncio.create_task(
                self._run_process_output_cleanup(), name="process-output-cleanup"
            )

    async def _debounce_process_output_cleanup(self) -> None:
        """Wait out the cooldown after the previous sweep.

        Kept as its own seam so tests can replace the wait instead of sleeping.
        """
        finished_at = self._cleanup_finished_at
        if finished_at is None:
            return
        remaining = _PROCESS_OUTPUT_CLEANUP_DEBOUNCE_SECONDS - (
            time.monotonic() - finished_at
        )
        if remaining > 0:
            await asyncio.sleep(remaining)

    async def _run_process_output_cleanup(self) -> None:
        while self._cleanup_requested:
            # Defer, never drop: a request that arrives while a sweep is running
            # must still be served, or the last request before an idle period is
            # lost with no task left to run it.
            await self._debounce_process_output_cleanup()
            self._cleanup_requested = False
            try:
                await self._cleanup_process_output_once()
            except Exception:
                logging.getLogger("vibe.unified_harness.processes").warning(
                    "background_process.operation_failed"
                )
            finally:
                # Timed from the end of the sweep so the cooldown caps the duty
                # cycle rather than the period, and arms even when the sweep
                # returned early or raised.
                self._cleanup_finished_at = time.monotonic()

    async def _cleanup_process_output_once(self) -> None:
        # Both read before measuring, so output written during the walk is counted
        # again and the remeasure window starts no later than the walk does.
        written_bytes = written_output_bytes()
        now = time.monotonic()
        storage_root = self._storage_root
        measurement = _PROCESS_OUTPUT_MEASUREMENTS.get(storage_root)
        if (
            measurement is not None
            and measurement.may_exceed_target(written_bytes, now) is False
        ):
            return
        if not await _process_output_may_exceed_target(
            storage_root, written_bytes, now
        ):
            return
        # Hold the global sweep lease across the pass to serialize concurrent
        # sweeps and coordinate with _acquire_session_lease, while leasing at
        # most one Session at a time so open file descriptors stay O(1).
        cleanup_lease = SessionLease(self._storage_root, "process-output-cleanup")
        try:
            await _maintenance_io(cleanup_lease.acquire)
        except HarnessSessionBusyError:
            return
        except BaseException:
            await finish_despite_cancellation(
                asyncio.to_thread(cleanup_lease.release),
                name="release-process-output-cleanup-lease",
            )
            raise
        candidates: list[_PruneCandidate] = []
        total = 0
        removed = 0
        try:
            unified_root = self._storage_root / "unified"
            session_ids = await _maintenance_io(_stored_session_ids, unified_root)
            # Recomputed every sweep on purpose. Memoising this across sweeps
            # would make a missed directory permanent instead of self-healing.
            with_process_output = await _maintenance_io(
                _stored_sessions_with_process_output, unified_root, session_ids
            )
            for session_id in session_ids:
                if session_id not in with_process_output:
                    # No output to reclaim, and every repair this branch would
                    # make is redone by the Runtime when the Session is next
                    # opened (_orphan_process, _record_recovered_start), so
                    # skipping defers rather than loses.
                    continue
                async with self._session_cleanup_claim(session_id) as claim:
                    if claim is None:
                        continue
                    (
                        session_bytes,
                        removed_now,
                        session_candidates,
                    ) = await self._scan_session_process_output(session_id, claim)
                    total += session_bytes
                    removed += removed_now
                    candidates.extend(session_candidates)
            prune_to = _process_output_prune_to()
            if total > prune_to:
                for session_id, group in groupby(
                    sorted(candidates), key=lambda candidate: candidate[2]
                ):
                    if total <= prune_to:
                        break
                    async with self._session_cleanup_claim(session_id) as claim:
                        if claim is None:
                            continue
                        total, removed_now = await self._prune_session_process_output(
                            session_id, group, total, prune_to
                        )
                        removed += removed_now
        finally:
            await finish_despite_cancellation(
                asyncio.to_thread(cleanup_lease.release),
                name="release-process-output-cleanup-lease",
            )
        with _PROCESS_OUTPUT_LOCK:
            _store_measurement(
                _ProcessOutputMeasurement(
                    storage_root=storage_root,
                    state=_OutputSwept(),
                    written_bytes_before=written_bytes,
                    measured_at=now,
                )
            )
        if removed:
            logging.getLogger("vibe.unified_harness.processes").info(
                "background_process.output_pruned"
            )

    @asynccontextmanager
    async def _session_cleanup_claim(
        self, session_id: str
    ) -> AsyncIterator[_CleanupSessionClaim | None]:
        claim = await self._claim_session_for_cleanup(session_id)
        if claim is None:
            yield None
            return
        try:
            yield claim
        finally:
            await finish_despite_cancellation(
                self._release_cleanup_claim(claim),
                name="release-process-output-cleanup-claim",
            )

    async def _claim_session_for_cleanup(
        self, session_id: str
    ) -> _CleanupSessionClaim | None:
        async with self._registry_lock:
            entry = self._sessions.get(session_id)
            if entry is not None:
                if entry.state != "open":
                    return None
                entry.maintenance_pins += 1
                return _PinnedCleanupClaim(session_id=session_id, entry=entry)
            if (
                session_id in self._loading_sessions
                or session_id in self._maintenance_sessions
            ):
                return None
            maintenance = asyncio.Event()
            self._maintenance_sessions[session_id] = maintenance
        lease = SessionLease(self._storage_root, session_id)
        try:
            await _maintenance_io(lease.acquire)
        except HarnessSessionBusyError:
            await finish_despite_cancellation(
                self._release_maintenance(session_id, maintenance),
                name="release-process-output-cleanup-maintenance",
            )
            return None
        except BaseException:
            await finish_despite_cancellation(
                self._release_cleanup_claim(
                    _OwnedCleanupClaim(
                        session_id=session_id, maintenance=maintenance, lease=lease
                    )
                ),
                name="release-process-output-cleanup-claim",
            )
            raise
        return _OwnedCleanupClaim(
            session_id=session_id, maintenance=maintenance, lease=lease
        )

    async def _release_cleanup_claim(self, claim: _CleanupSessionClaim) -> None:
        match claim:
            case _OwnedCleanupClaim(
                session_id=session_id, maintenance=maintenance, lease=lease
            ):
                try:
                    if lease.held:
                        await asyncio.to_thread(lease.release)
                finally:
                    await self._release_maintenance(session_id, maintenance)
            case _PinnedCleanupClaim(session_id=session_id, entry=entry):
                async with self._registry_lock:
                    if self._sessions.get(session_id) is entry:
                        entry.maintenance_pins -= 1
                await self._evict_if_idle(session_id, propagate=False)
            case _:
                assert_never(claim)

    async def _scan_session_process_output(
        self, session_id: str, claim: _CleanupSessionClaim
    ) -> tuple[int, int, builtins.list[_PruneCandidate]]:
        store = self._store(session_id)
        if isinstance(claim, _OwnedCleanupClaim):
            try:
                stored = await _maintenance_io(store.load)
                process_ids = {
                    process.process_id for process in stored.runtime_state.processes
                }
                protected_process_ids = process_ids | {
                    prepared.process_id
                    for action in stored.runtime_state.actions
                    if action.state in {"pending", "running"}
                    and (prepared := action.prepared_process_start) is not None
                }
                stale_process_ids = {
                    process.process_id
                    for process in stored.runtime_state.processes
                    if process.status == "running"
                }
                stale_process_ids.update(protected_process_ids - process_ids)
                for process_id in stale_process_ids:
                    await _maintenance_io(
                        ProcessOutputStore.ensure_unavailable,
                        store.session_root,
                        process_id,
                    )
                reconciled = await _maintenance_io(store.reconcile_orphaned_processes)
                for _process in reconciled:
                    logging.getLogger("vibe.unified_harness.processes").warning(
                        "background_process.orphaned"
                    )
                stored = await _maintenance_io(store.load)
            except Exception:
                return 0, 0, []
        else:
            try:
                stored = await _maintenance_io(store.load)
            except Exception:
                return 0, 0, []
            protected_process_ids = {
                process.process_id for process in stored.runtime_state.processes
            }
            protected_process_ids.update(
                prepared.process_id
                for action in stored.runtime_state.actions
                if action.state in {"pending", "running"}
                and (prepared := action.prepared_process_start) is not None
            )
        # Only remove an empty processes/ root under an exclusive unloaded-Session
        # lease; a pinned loaded Session can still start new processes concurrently.
        removed = await _maintenance_io(
            ProcessOutputStore.discard_unreferenced,
            store.session_root,
            protected_process_ids,
            remove_empty_root=isinstance(claim, _OwnedCleanupClaim),
        )
        session_bytes = 0
        candidates: list[_PruneCandidate] = []
        for process in stored.runtime_state.processes:
            if process.status == "running":
                continue
            try:
                output = await _maintenance_io(
                    ProcessOutputStore.recover, store.session_root, process.process_id
                )
                removed += await _maintenance_io(output.discard_quarantines)
                size = await _maintenance_io(output.stored_bytes)
            except (OSError, ValueError):
                continue
            session_bytes += size
            output_state = output.state
            if size > 0 and output_state.finalized and output_state.output_available:
                candidates.append((
                    process.finished_at or process.created_at,
                    process.process_id,
                    session_id,
                    size,
                ))
        return session_bytes, removed, candidates

    async def _prune_session_process_output(
        self,
        session_id: str,
        group: Iterable[_PruneCandidate],
        total: int,
        prune_to: float,
    ) -> tuple[int, int]:
        store = self._store(session_id)
        try:
            stored = await _maintenance_io(store.load)
        except (HarnessInvalidSessionStoreError, OSError):
            try:
                exists = await _maintenance_io(lambda: store.exists)
            except (HarnessInvalidSessionStoreError, OSError):
                exists = True
            if not exists:
                for _finished_at, _process_id, _sid, recorded_size in group:
                    total -= min(total, recorded_size)
            return total, 0
        processes_by_id = {
            process.process_id: process for process in stored.runtime_state.processes
        }
        removed = 0
        for _finished_at, process_id, _sid, recorded_size in group:
            if total <= prune_to:
                break
            process = processes_by_id.get(process_id)
            if process is None:
                total -= min(total, recorded_size)
                continue
            if process.status == "running":
                continue
            try:
                output = await _maintenance_io(
                    ProcessOutputStore.recover, store.session_root, process_id
                )
            except FileNotFoundError:
                total -= min(total, recorded_size)
                continue
            except (OSError, ValueError):
                continue
            before = await _maintenance_io(output.stored_bytes)
            removed_now = await _maintenance_io(output.prune)
            removed += removed_now
            remaining = max(0, before - removed_now)
            total -= min(total, max(0, recorded_size - remaining))
        return total, removed

    async def _release_maintenance(
        self, session_id: str, maintenance: asyncio.Event
    ) -> None:
        async with self._registry_lock:
            if self._maintenance_sessions.get(session_id) is maintenance:
                del self._maintenance_sessions[session_id]
            maintenance.set()

    def _discard(self, session_id: str) -> None:
        self._store(session_id).delete()

    def _guard_open(self, error_type: type[RuntimeError] = RuntimeError) -> None:
        if self._closed:
            raise error_type("The Unified Harness session backend host is closed")


def create_harness_host(
    storage_root: str | os.PathLike[str] | None = None,
    *,
    history_policy: HistoryLoadPolicy | None = None,
    http_transport_pool: HttpTransportPool | None = None,
) -> UnifiedHarnessSessionBackendHost:
    return UnifiedHarnessSessionBackendHost(
        Path(storage_root).expanduser().resolve() if storage_root is not None else None,
        history_policy=history_policy,
        http_transport_pool=http_transport_pool,
    )


_LIVE_CHILD_ATTEMPTS = 2
"""Lookups of a subagent's loaded Session: one that closes after the lookup is
looked up again, then read from its store."""


def _stored_process(stored: StoredSession, process_id: str) -> ManagedProcessV1:
    process = next(
        (
            item
            for item in stored.runtime_state.processes
            if item.process_id == process_id
        ),
        None,
    )
    if process is None:
        raise HarnessSessionError(
            "unknown_process",
            "Unknown background process",
            details={"process_id": process_id},
        )
    return process


def _orphan_stored_processes(
    storage_root: Path, session_id: str, process_id: str
) -> ManagedProcessV1:
    """Mark a closed Session's running processes orphaned, their output
    unavailable first, as the output cleanup does; return ``process_id``'s.
    """
    store = UnifiedSessionStore(storage_root, session_id)
    for process in store.load().runtime_state.processes:
        if process.status == "running":
            ProcessOutputStore.ensure_unavailable(
                store.session_root, process.process_id
            )
    store.reconcile_orphaned_processes()
    return _stored_process(store.load(), process_id)


async def _maintenance_io[**P, ResultT](
    call: Callable[P, ResultT], *args: P.args, **kwargs: P.kwargs
) -> ResultT:
    task = asyncio.create_task(asyncio.to_thread(call, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await task
        except Exception:
            # The cancel wins, but a caller that then reads the disk must not miss why
            # the work stopped halfway.
            logger.warning(
                "Maintenance work failed after its caller was cancelled", exc_info=True
            )
        raise


async def _finish_through_cancel[ResultT](
    task: asyncio.Task[ResultT], failure: str
) -> ResultT:
    """Wait for ``task`` to finish, however often the caller is cancelled.

    A cancel wins once the task is done: the task's own error is then logged
    as ``failure`` and the cancel propagates.
    """
    cancel: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.wait((task,))
        except asyncio.CancelledError as error:
            cancel = error
    if cancel is None:
        return task.result()
    if not task.cancelled() and isinstance(task.exception(), Exception):
        logger.warning(failure, exc_info=task.exception())
    raise cancel


def _snapshot(projection: ProjectionStateV1, history_limit: int) -> SessionSnapshot:
    state = with_session_preview(projection.snapshot)
    history = state.history
    entries = history_window(history.entries, history_limit)
    return SessionSnapshot(
        state=state.model_copy(
            update={
                "history": LatestPublicHistoryPage(
                    entries=entries, cursor=history.cursor
                )
            }
        ),
        history_limit=history_limit,
        watermark=projection.watermark,
    ).model_copy(deep=True)


def _validate_child_runtime_state(
    state: RuntimeStateV3,
    *,
    identity: SubagentSessionIdentity,
    binding: LocalChildSessionBinding,
    spawn_key: str,
) -> None:
    metadata = state.session_metadata
    if state.identity != identity:
        raise ValueError("child Session identity conflicts with its parent record")
    if metadata.subagent_spawn_key != spawn_key:
        raise ValueError("child Session spawn key conflicts with its parent record")
    if (
        metadata.subagent_template_digest != binding.template_digest
        or metadata.subagent_policy_ceiling_digest != binding.policy_ceiling_digest
    ):
        raise ValueError("child Session binding conflicts with its parent record")


def _tree_child_session_ids(state: RuntimeStateV3, session_root: Path) -> list[str]:
    if state.subagents is None:
        return []
    return sorted({
        child.child_session_id
        for child in known_child_records(
            state.subagents, ClosedSubagentLog(session_root)
        )
    })


def _tree_deletion_plan(
    state: RuntimeStateV3, session_root: Path
) -> DeletingSessionTree | None:
    """The deletion order to record before removing this root, if it needs one.

    A root with children publishes one so a crash resumes where it stopped. A
    childless root has nothing to resume -- its store goes in a single `rmtree`
    -- and the plan's only reader is the deletion loop, so recording it would
    put the whole ledger through a generation write purely to delete it. That
    write answers to the document cap, which is the one thing a Session too
    large to republish must not have to pass on its way out.
    """
    if isinstance(state.lifecycle, DeletingSessionTree):
        return None
    children = _tree_child_session_ids(state, session_root)
    if not children:
        return None
    return DeletingSessionTree(
        ordered_child_session_ids=children, deleted_child_session_ids=[]
    )


def _child_turn_outcome(
    state: PublicSessionState, generation: int, turn_id: str
) -> ChildTurnOutcome:
    turn = state.latest_turn
    if turn is None or turn.id != turn_id:
        raise RuntimeError("child Session does not retain the requested generation")
    if isinstance(turn, CompletedPublicTurn):
        stated_reason = (
            turn.skip_reason
            if turn.skip_reason is not None
            else turn.reject_reason
            if turn.reject_reason is not None
            else turn.repeated_tool_failure
        )
        if stated_reason is not None:
            # A skipped, rejected or stopped Turn has no answer of its own; the stated
            # reason is its answer. A ``pre_llm_call`` skip may give no reason.
            output: list[JsonValue] = (
                [{"type": "text", "text": stated_reason}] if stated_reason else []
            )
            final_answer = stated_reason
        else:
            output, final_answer = _assistant_output(state, turn_id)
        return CompletedChildTurnOutcome(
            generation=generation,
            turn_id=turn_id,
            completed_at_unix_ms=turn.completed_at,
            output=output,
            final_answer=final_answer,
        )
    if isinstance(turn, FailedPublicTurn):
        return FailedChildTurnOutcome(
            generation=generation,
            turn_id=turn_id,
            completed_at_unix_ms=turn.completed_at,
            failure=SubagentFailure(
                code=turn.error.code or "subagent_turn_failed",
                message=turn.error.message,
                retryable=False,
            ),
        )
    if isinstance(turn, InterruptedPublicTurn):
        return InterruptedChildTurnOutcome(
            generation=generation,
            turn_id=turn_id,
            completed_at_unix_ms=turn.completed_at,
            reason=turn.reason or "interrupted by parent",
        )
    raise RuntimeError("child Turn is still running")


def _assistant_output(
    state: PublicSessionState, turn_id: str
) -> tuple[list[JsonValue], str]:
    for entry in reversed(state.history.entries):
        if entry.get("type") != "message":
            continue
        if entry.get("turnId") != turn_id or entry.get("role") != "assistant":
            continue
        if _is_discarded(entry):
            # The Core never accepted this draft: it is not the Turn's answer.
            continue
        raw_content = entry.get("content")
        if not isinstance(raw_content, list):
            break
        output = cast(list[JsonValue], raw_content)
        text_parts: list[str] = []
        for block in output:
            if not isinstance(block, dict) or block.get("type") != "text":
                continue
            text = block.get("text")
            if isinstance(text, str):
                text_parts.append(text)
        return output, "".join(text_parts)
    return [], ""


def _is_discarded(entry: JsonObject) -> bool:
    outcome = entry.get("outcome")
    return isinstance(outcome, dict) and outcome.get("type") == "discarded"


def _public_state(
    session_id: str,
    created_at: int,
    history: list[InteropHistoryMessageV1],
    metadata: SessionMetadataV1,
) -> PublicSessionState:
    entries: list[JsonObject] = []
    for index, message in enumerate(history):
        if isinstance(message, InteropToolMessageV1):
            continue
        summary = _summary_details(message)
        if summary is not None:
            entries.append({
                **_checkpoint_base(session_id, created_at),
                "id": f"checkpoint-summary-{imported_entry_id(index)}",
                "kind": SUMMARY_CHECKPOINT_KIND,
                "message": "Conversation summarized",
                "details": summary,
            })
            continue
        # Host-injected input stays model-visible but was never shown.
        if isinstance(message, InteropUserMessageV1) and content_is_injected(
            message.content
        ):
            continue
        user_display_content: JsonValue = None
        if isinstance(message, InteropAssistantMessageV1):
            content = [
                public_content_block(part.content)
                for part in message.parts
                if isinstance(part, InteropAssistantContentPartV1)
            ]
        else:
            # What the user typed, before a pre_agent hook rewrote or extended it.
            content = [
                public_content_block(part)
                for part in displayed_user_content(message.content)
            ]
            # The display annotation is presentation, not Runtime identity, so
            # it outlives the metadata stripped above.
            user_display_content = next(
                (
                    display
                    for part in message.content
                    if (display := _user_display_content(part.meta)) is not None
                ),
                None,
            )
        # A user message stays even when a pre_agent hook's text is all it holds,
        # as the live projection keeps it: the Core still holds that turn.
        if not content and message.role != "user":
            continue
        entries.append({
            "type": "message",
            "id": imported_entry_id(index),
            "sessionId": session_id,
            "turnId": None,
            "createdAt": created_at,
            "updatedAt": created_at,
            "generationStatus": "completed",
            "relatedEntryId": None,
            "inputEntryId": None,
            "role": message.role,
            "content": content,
            "source": "harness",
            **(
                {"outcome": {"type": "committed"}}
                if message.role == "assistant"
                else {}
            ),
            **(
                {"userDisplayContent": user_display_content}
                if message.role == "user" and user_display_content is not None
                else {}
            ),
        })
    return PublicSessionState(
        session=PublicSession(
            id=session_id,
            root_session_id=metadata.root_session_id,
            parent_session_id=metadata.parent_session_id,
            status=IdleSessionStatus(),
            created_at=created_at,
            updated_at=created_at,
        ),
        history=LatestPublicHistoryPage(entries=entries, cursor=HistoryCursor()),
        turn_queue=TurnQueue(items=[], paused=False, max_items=TURN_QUEUE_MAX_ITEMS),
    )


def _rehome_public_history(
    history: Sequence[JsonObject], session_id: str
) -> list[JsonObject]:
    return [cast(JsonObject, {**entry, "sessionId": session_id}) for entry in history]


@dataclass(frozen=True, slots=True)
class _Summary:
    """A summary of part of a conversation, and the history it was written from.

    ``details`` is what the summary checkpoint shows, ``message`` the text the
    model reads in place of the summarized part, and ``expected_last_entry_id``
    the last public history entry when the summary was written.
    """

    details: SummaryCheckpointDetails
    message: str
    expected_last_entry_id: str | None


def _last_entry_id(public: PublicSessionState) -> str | None:
    entries = public.history.entries
    entry_id = entries[-1].get("id") if entries else None
    return entry_id if isinstance(entry_id, str) else None


def _refuse_empty_summary(
    messages: Sequence[JsonValue], anchor: int, scope: SummaryScope
) -> None:
    """Refuse a summary of a part of the Core context that holds no message.

    A message a pre_agent hook blocked never reached the model: from the last
    one, as before the first, there is nothing to summarize.
    """
    summarized = messages[anchor:] if scope == "from_here" else messages[:anchor]
    if not summarized:
        raise ValueError(
            "There is nothing before this message to summarize."
            if scope == "up_to_here"
            else "There is nothing from this message on to summarize."
        )


def _rewind_checkpoint_id(entry_id: str) -> str:
    return f"checkpoint-rewind-{entry_id}"


def _rewind_checkpoint_entry(session_id: str, entry_id: str, now: int) -> JsonObject:
    """The checkpoint ending a history rewound before the user entry ``entry_id``."""
    return {
        **_checkpoint_base(session_id, now),
        "id": _rewind_checkpoint_id(entry_id),
        "kind": "rewind",
        "message": "Conversation rewound",
        "details": {"entryId": entry_id, "restoreFiles": False, "inplace": True},
    }


def _summary_checkpoint_entry(
    session_id: str, at: int, details: SummaryCheckpointDetails, cut_at: int
) -> JsonObject:
    """The checkpoint holding a summary, in place of the part it summarizes.

    Its id names the cut, so summarizing again around the same entry adds a
    new checkpoint rather than one a client already has. It is dated ``at``,
    where it stands in the history, and updated at ``cut_at``, when the cut
    happened: a reader tells a reply from before the cut by that time.
    """
    return {
        **_checkpoint_base(session_id, at),
        "updatedAt": cut_at,
        "id": f"checkpoint-summary-{details.entry_id}-{cut_at}",
        "kind": SUMMARY_CHECKPOINT_KIND,
        "message": "Conversation summarized",
        "details": details.model_dump(mode="json"),
    }


def _checkpoint_base(session_id: str, at: int) -> JsonObject:
    return {
        "type": "checkpoint",
        "sessionId": session_id,
        "turnId": None,
        "createdAt": at,
        "updatedAt": at,
        "generationStatus": "completed",
        "relatedEntryId": None,
        "inputEntryId": None,
    }


@dataclass(frozen=True, slots=True)
class _CutMark:
    """Where and when a cut happens: the Session, its user entry, the time."""

    session_id: str
    entry_id: str
    now: int


@dataclass(frozen=True, slots=True)
class _Kept:
    """What a Session keeps after a cut, in public history and Core context."""

    entries: list[JsonObject]
    messages: list[JsonValue]
    history: list[InteropHistoryMessageV1]
    keeps_latest_turn: bool


def _kept_by_cut(
    entries: Sequence[JsonObject],
    public_anchor: int,
    messages: list[JsonValue],
    history: list[InteropHistoryMessageV1],
    anchor: int,
    mark: _CutMark,
    summary: _Summary | None,
) -> _Kept:
    """What a rewind, or a summary of either side of the user entry, keeps.

    ``public_anchor`` and ``anchor`` index the entry in the public history and
    in the Core context. A rewind or a ``from_here`` summary keeps what comes
    before the entry's turn; an ``up_to_here`` summary keeps the turn and what
    follows, under a checkpoint dated just before the entry.
    """
    turn_start = turn_public_start(entries, public_anchor)
    if summary is not None and summary.details.scope == "up_to_here":
        created_at = entries[public_anchor].get("createdAt")
        at = created_at - 1 if isinstance(created_at, int) else mark.now
        message = _marked_summary(summary)
        return _Kept(
            entries=[
                _summary_checkpoint_entry(
                    mark.session_id, at, summary.details, mark.now
                ),
                *entries[turn_start:],
            ],
            messages=[_injected(message), *messages[anchor:]],
            history=[_interop_user(message), *history[anchor:]],
            keeps_latest_turn=True,
        )
    if summary is None:
        checkpoint = _rewind_checkpoint_entry(mark.session_id, mark.entry_id, mark.now)
        return _Kept(
            entries=[*entries[:turn_start], checkpoint],
            messages=messages[:anchor],
            history=history[:anchor],
            keeps_latest_turn=False,
        )
    message = _marked_summary(summary)
    return _Kept(
        entries=[
            *entries[:turn_start],
            _summary_checkpoint_entry(
                mark.session_id, mark.now, summary.details, mark.now
            ),
        ],
        messages=[*messages[:anchor], _injected(message)],
        history=[*history[:anchor], _interop_user(message)],
        keeps_latest_turn=False,
    )


SUMMARY_META_KEY = "vibe_summary"


def _marked_summary(summary: _Summary) -> JsonObject:
    """The Core user message holding ``summary``, marked so a fork shows it as a summary."""
    return {
        "role": "user",
        "content": [
            {
                "type": "text",
                "text": summary.message,
                "_meta": {
                    SUMMARY_META_KEY: cast(
                        JsonValue, summary.details.model_dump(mode="json")
                    )
                },
            }
        ],
    }


def _summary_details(message: InteropHistoryMessageV1) -> JsonObject | None:
    """The summary checkpoint details a summary message carries, if it is one."""
    if message.role != "user" or not message.content:
        return None
    meta = message.content[0].meta
    details = None if meta is None else meta.get(SUMMARY_META_KEY)
    try:
        parsed = SummaryCheckpointDetails.model_validate(details)
    except ValidationError:
        return None
    return cast(JsonObject, parsed.model_dump(mode="json"))


def _unpublished_context(messages: Sequence[JsonValue]) -> Iterator[str]:
    """The text of the user messages the Runtime or Core injected into ``messages``.

    The public history shows what the user and the model said, not what was
    added to the model context besides, such as a compaction's handoff. Notes
    of standing instructions are left out, and so is an earlier summary, which
    its checkpoint shows.
    """
    for item in messages:
        if not isinstance(item, dict) or item.get("source") != "injection":
            continue
        if item.get("instructions") is not None:
            continue
        message = item.get("message")
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        blocks = (
            [block for block in content if isinstance(block, dict)]
            if isinstance(content, list)
            else []
        )
        if any(
            isinstance(meta := block.get("_meta"), dict) and SUMMARY_META_KEY in meta
            for block in blocks
        ):
            continue
        text = "\n\n".join(
            text
            for block in blocks
            if block.get("type") == "text"
            and isinstance(text := block.get("text"), str)
        )
        if text.strip():
            yield text


def _injected(message: JsonValue) -> JsonValue:
    """A Core seed message the Runtime added, rather than the conversation."""
    return {"message": message, "source": "injection", "turn_index": None}


def _interop_user(message: JsonObject) -> InteropUserMessageV1:
    return InteropUserMessageV1.model_validate({"content": message["content"]})


# The fields of Core's `ConversationMessage`; a message with others, such as an
# instructions note, falls back to a rebuild, which loses them.
_SEEDABLE_MESSAGE_KEYS = frozenset({"message", "source", "turn_index", "turn_id"})


def _cut_checkpoint(
    session_id: str,
    messages: list[JsonValue],
    history: list[InteropHistoryMessageV1],
    config: RustHarnessConfig,
    attachments_root: Path | None,
) -> dict[str, JsonValue]:
    """The checkpoint a rewind or summary cut keeps.

    ``_kept_checkpoint`` when the kept messages reuse as a seed, else
    ``_create_checkpoint`` rebuilt from the kept history. Combined into one
    function so a caller moving the cut off the event loop pays one thread
    hop, not two: both still canonically encode the whole kept conversation,
    which is most of what either costs.
    """
    return _kept_checkpoint(messages, config) or _create_checkpoint(
        session_id,
        history,
        config,
        attachments_root=attachments_root,
        keep_interop_metadata=True,
        create_session_root=False,
    )


def _kept_checkpoint(
    messages: list[JsonValue], config: RustHarnessConfig
) -> dict[str, JsonValue] | None:
    """A Core seeded with stored messages unchanged, so the store reuses their chunks."""
    seed: list[JsonValue] = []
    for item in messages:
        if not isinstance(item, dict) or item.keys() - _SEEDABLE_MESSAGE_KEYS:
            return None
        message = item.get("message")
        if not isinstance(message, dict) or message.get("role") == "system":
            return None
        seed.append({
            "message": message,
            "source": item.get("source"),
            "turn_index": item.get("turn_index"),
            "turn_id": item.get("turn_id"),
        })
    try:
        core = HarnessSession.create(
            config.model_dump_json(by_alias=True),
            "[]",
            canonical_json({"messages": seed}).decode(),
        )
    except ValueError:
        # A seed is checked more strictly than a rebuilt history, e.g. for
        # complete tool exchanges; what it refuses still rewinds by a rebuild.
        return None
    try:
        return cast(dict[str, JsonValue], json.loads(core.checkpoint()))
    finally:
        core.close()


def _create_checkpoint(
    session_id: str,
    history: list[InteropHistoryMessageV1],
    config: RustHarnessConfig | None = None,
    *,
    attachments_root: Path | None = None,
    keep_interop_metadata: bool = False,
    create_session_root: bool = True,
) -> dict[str, JsonValue]:
    """Build a Core around a transcript it did not record itself.

    History arriving from elsewhere is handed over without its Runtime
    metadata: the client message ids in it name entries of the session it was
    written in, and a session importing it publishes the turns under ids of its
    own. Only the user display annotation and a pre_agent hook's marks are kept,
    since they describe how a message is shown rather than which session
    recorded it. A rewind is the
    exception -- the transcript is the session's own, cut short, and the
    entries it keeps are still published under the ids recorded in it -- so it
    asks to keep the metadata rather than lose the ids the conversation it goes
    on being is addressed by. Opaque provider reasoning payloads are conversation
    data rather than Runtime identity, so those remain available for model replay.
    """
    core_history: list[JsonValue] = []
    for message in history:
        value = message.model_dump(
            mode="json", by_alias=True, exclude={"content", "parts"}
        )
        if isinstance(message, InteropAssistantMessageV1):
            value["content"] = [
                (
                    _core_content_block(
                        part.content,
                        attachments_root=attachments_root,
                        keep_interop_metadata=keep_interop_metadata,
                        create_session_root=create_session_root,
                    )
                    if isinstance(part, InteropAssistantContentPartV1)
                    else (
                        _core_assistant_part(
                            part, keep_interop_metadata=keep_interop_metadata
                        )
                    )
                )
                for part in message.parts
            ]
        else:
            value["content"] = [
                _core_content_block(
                    part,
                    attachments_root=attachments_root,
                    keep_interop_metadata=keep_interop_metadata,
                    create_session_root=create_session_root,
                )
                for part in message.content
            ]
        if not keep_interop_metadata:
            value.pop("_meta", None)
        core_history.append(cast(JsonValue, value))
    core = HarnessSession.create(
        (config or _core_config(session_id)).model_dump_json(by_alias=True),
        canonical_json(core_history).decode(),
    )
    try:
        return cast(dict[str, JsonValue], json.loads(core.checkpoint()))
    finally:
        core.close()


def _core_content_block(
    block: object,
    *,
    attachments_root: Path | None,
    keep_interop_metadata: bool,
    create_session_root: bool = True,
) -> dict[str, JsonValue]:
    """The Core block for a transferred one.

    An image kept with its file names a file of the session it came from, so
    its bytes are saved into this session's attachments and the block names
    that copy. An earlier exporter marked such an image with `file_fallback`;
    it becomes the same embedded file image.
    """
    if isinstance(block, InteropImageContentBlockV1):
        if block.file_fallback is None:
            image: object = RustImageContentBlock(
                data=block.data,
                mime_type=block.mime_type,
                annotations=block.annotations,
                _meta=block.meta if keep_interop_metadata else None,
            )
        else:
            if attachments_root is None:
                raise ValueError(
                    "Imported file image has no destination attachments directory"
                )
            image = file_image_content_block(
                data=block.data,
                uri=save_imported_image(
                    block.data,
                    mime_type=block.mime_type,
                    attachments_root=attachments_root,
                    create_session_root=create_session_root,
                ),
                mime_type=block.mime_type,
                annotations=block.annotations,
            )
        return cast(
            dict[str, JsonValue],
            cast(Any, image).model_dump(mode="json", by_alias=True, exclude_none=True),
        )
    if (
        attachments_root is not None
        and isinstance(block, RustEmbeddedResourceContentBlock)
        and is_file_image(block)
    ):
        resource = cast(RustBlobResourceContents, block.resource)
        mime_type = cast(str, resource.mime_type)
        block = block.model_copy(
            update={
                "resource": resource.model_copy(
                    update={
                        "uri": save_imported_image(
                            resource.blob,
                            mime_type=mime_type,
                            attachments_root=attachments_root,
                            create_session_root=create_session_root,
                        )
                    }
                )
            }
        )

    value = cast(
        JsonValue,
        cast(Any, block).model_dump(mode="json", by_alias=True, exclude_none=True),
    )
    if keep_interop_metadata:
        return cast(dict[str, JsonValue], value)
    projected = cast(dict[str, JsonValue], _without_interop_metadata(value))
    # The display annotation and a pre_agent hook's marks are presentation, not
    # Runtime identity: keeping them lets the copy show the message as the user
    # sent it, and publish it so again when it is itself forked. The injected
    # mark keeps what Vibe told the model alone hidden, and never a request.
    meta = getattr(block, "meta", None)
    kept: dict[str, JsonValue] = {}
    display = _user_display_content(meta)
    if display is not None:
        kept[_USER_DISPLAY_CONTENT_META_KEY] = display
    if isinstance(meta, dict):
        for key in (
            HOOK_ORIGINAL_TEXT_META_KEY,
            HOOK_CONTEXT_META_KEY,
            LOOP_INSTRUCTIONS_META_KEY,
            OMIT_FROM_CUT_META_KEY,
            INJECTED_META_KEY,
            SUMMARY_META_KEY,
        ):
            if key in meta:
                kept[key] = cast(JsonValue, meta[key])
    if kept:
        projected["_meta"] = kept
    return projected


def _core_assistant_part(
    part: object, *, keep_interop_metadata: bool
) -> dict[str, JsonValue]:
    value = cast(
        dict[str, JsonValue],
        cast(Any, part).model_dump(mode="json", by_alias=True, exclude_none=True),
    )
    if keep_interop_metadata:
        return value

    projected = cast(dict[str, JsonValue], _without_interop_metadata(value))
    if isinstance(part, RustReasoningPart) and isinstance(part.meta, dict):
        # This one metadata field is opaque provider conversation state. Keeping
        # only it avoids carrying foreign Runtime IDs into the imported session.
        payloads = part.meta.get(_REASONING_PAYLOADS_META_KEY)
        if isinstance(payloads, list):
            projected["_meta"] = {_REASONING_PAYLOADS_META_KEY: payloads}
    return projected


def _user_display_content(meta: object) -> JsonObject | None:
    if not isinstance(meta, dict):
        return None
    display = cast(dict[str, object], meta).get(_USER_DISPLAY_CONTENT_META_KEY)
    return cast(JsonObject, display) if isinstance(display, dict) else None


def _journal_preserves_interop_history(journal: Sequence[JournalRecordV1]) -> bool:
    """Whether journal replay only changes the public session envelope.

    A rename, such as an automatic title, can land after the last Core
    checkpoint and leave an idle stored session with one projection delta. A
    set-envelope operation cannot add, remove, or replace conversation entries,
    so the checkpoint's exported history remains current. Every other journal
    record still requires a live Runtime to fold it before fork or rewind.
    """
    return all(
        isinstance(record, ProjectionDeltaRecordV1)
        and all(
            isinstance(operation, SetEnvelopeOp) for operation in record.payload.delta
        )
        for record in journal
    )


def _unsettled_session_message(
    operation: Literal["rewind", "fork", "summarize"],
    unsettled: Sequence[str],
    *,
    advice: str = "Try again when it finishes.",
) -> str:
    """Tell the user why a rewind or fork has to wait, short enough for a notice.

    Reasons are listed while they fit the budget; the rest are counted, once
    per distinct reason.
    """
    if not unsettled:
        return f"Cannot {operation} yet: the session is still working. {advice}"
    shown = [unsettled[0]]
    for reason in unsettled[1:]:
        if len("; ".join([*shown, reason])) > _UNSETTLED_REASONS_BUDGET:
            break
        shown.append(reason)
    if hidden := len(unsettled) - len(shown):
        shown.append(f"{hidden} more")
    return f"Cannot {operation} yet: {'; '.join(shown)}. {advice}"


def _running_processes(runtime_state: RuntimeStateV3) -> list[ManagedProcessV1]:
    """The session's background processes that still run."""
    return [
        process for process in runtime_state.processes if process.status == "running"
    ]


def _refuse_unsettled_besides_processes(
    runtime_state: RuntimeStateV3, operation: Literal["rewind", "fork", "summarize"]
) -> None:
    """Refuse ``operation`` for unfinished work that stopping processes would not end.

    The refusal lists all unfinished work, running processes included.
    """
    if runtime_state.unsettled_work(besides_running_processes=True):
        raise ValueError(
            _unsettled_session_message(operation, runtime_state.unsettled_work())
        )


def _refuse_a_turn_on_its_way(
    session: UnifiedHarnessSessionBackend,
    runtime: DurableSessionRuntime,
    *,
    operation: Literal["rewind", "summarize"] = "summarize",
) -> None:
    """Refuse a rewind or summary a Turn would land in: one being started,
    reserved, scheduled, or input Core holds that would start one.
    """
    if (
        session._turn_start_under_way()
        or runtime.waits_with_input
        or session._has_pending_turns()
        or session._reserved_turn_id is not None
    ):
        raise _cut_conflict(operation)


def _refuse_what_arrived_during_the_cut(
    session: UnifiedHarnessSessionBackend,
    runtime: DurableSessionRuntime,
    operation: Literal["rewind", "summarize"],
) -> None:
    """Refuse a rewind or summary whose cut the Session moved on from.

    The cut ran off the event loop with the turn-start boundary held, so a
    Turn start waiting on that boundary lands after the cut and is no
    conflict. A Turn reserved or scheduled, or a Session closed meanwhile,
    refuses either cut. Input Core now holds that would start a Turn, such as
    a child's result, refuses a rewind, which drops Core's pending input; a
    summary carries it over, and it wakes the agent once the summary is done.
    """
    if session._closed:
        raise HarnessSessionClosedDuringCutError(session.session_id, operation)
    if (
        (operation == "rewind" and runtime.waits_with_input)
        or session._has_pending_turns()
        or session._reserved_turn_id is not None
    ):
        raise _cut_conflict(operation)


async def _settle_landed_cut(
    session: UnifiedHarnessSessionBackend,
    runtime: DurableSessionRuntime,
    announced: Sequence[ManagedProcessV1],
) -> None:
    """Finish a cut whose context replacement landed.

    The staged workspace move is dropped whatever else fails: it would land
    on a transcript that no longer asked for it.
    """
    try:
        await runtime.announce_rewind_stops(announced)
    finally:
        await session.drop_workspace_move()


@contextmanager
def _refused_if_closed_meanwhile(
    session: UnifiedHarnessSessionBackend, operation: Literal["rewind", "summarize"]
) -> Iterator[None]:
    """Report the Runtime's refusal to work once closed as the Session having
    been deleted or shut down during the cut, not as an internal error. The
    Runtime raises ``RuntimeError`` once closed; its closed Core raises
    ``ValueError``.
    """
    try:
        yield
    except HarnessSessionError:
        raise
    except (RuntimeError, ValueError) as failed:
        if session._closed:
            raise HarnessSessionClosedDuringCutError(
                session.session_id, operation
            ) from failed
        raise


def _refuse_a_rewind_that_landed(public: PublicSessionState, entry_id: str) -> None:
    """Refuse, as a conflict, a rewind to the user entry the last rewind cut.

    The history then ends with that rewind's checkpoint, and the entry is
    gone: a client retrying a rewind whose reply it lost learns it landed,
    rather than that it named an entry the Session never held. Once any
    public entry follows that checkpoint, such as a later Turn's or a child
    result's, a retry is not recognized and is refused as naming an entry
    the history no longer holds.
    """
    if _last_entry_id(public) == _rewind_checkpoint_id(entry_id):
        raise HarnessRewindConflictError(already_rewound_entry_id=entry_id)


def _cut_conflict(
    operation: Literal["rewind", "summarize"],
) -> HarnessRewindConflictError | HarnessSummaryConflictError:
    if operation == "rewind":
        return HarnessRewindConflictError()
    return HarnessSummaryConflictError()


def _pending_notifications(
    checkpoint: Mapping[str, JsonValue], *, announced: Sequence[ManagedProcessV1]
) -> list[JsonValue]:
    """The notifications Core holds for its next Turn, as saved, but those
    about the processes ``announced`` anew.

    A checkpoint an earlier build wrote may hold them as ``pending`` or
    ``ready`` entries of ``notifications`` instead of ``pending_input``.
    """
    announced_ids = {process.process_id for process in announced}
    notifications: list[JsonValue] = []
    for saved in _saved_pending_notifications(checkpoint):
        notification = RustHarnessNotification.model_validate(saved)
        if (
            isinstance(notification.source, RustBackgroundProcessNotificationSource)
            and notification.source.process_id in announced_ids
        ):
            continue
        notifications.append(saved)
    return notifications


def _saved_pending_notifications(
    checkpoint: Mapping[str, JsonValue],
) -> Iterator[JsonValue]:
    for key, kinds in (
        ("notifications", ("pending", "ready")),
        ("pending_input", ("notification",)),
    ):
        entries = checkpoint.get(key)
        for entry in entries if isinstance(entries, list) else ():
            if isinstance(entry, dict) and entry.get("type") in kinds:
                yield entry["notification"]


def _refuse_what_stopping_would_not_lift(
    runtime: DurableSessionRuntime,
    operation: Literal["rewind", "fork", "summarize"],
    entry_id: str | None,
    *,
    turn_id: str | None = None,
    before_entry_id: str | None = None,
) -> None:
    """Refuse ``operation`` for what stopping the running processes would not
    lift: other unfinished work, or an unknown ``entry_id``.
    """
    _refuse_unsettled_besides_processes(runtime.runtime_state, operation)
    entries = runtime.projection.history.entries
    if entry_id is not None and not (
        injected_turn_public_cut(entries, turn_id, before_entry_id) is not None
        if turn_id is not None
        else holds_user_entry(entries, entry_id)
    ):
        if operation == "fork":
            raise HarnessForkEntryNotFoundError(entry_id)
        raise ValueError(f"Cannot {operation} from unknown user entry: {entry_id}")


async def _stop_or_refuse_running_processes(
    session: UnifiedHarnessSessionBackend,
    operation: Literal["rewind", "fork", "summarize"],
    entry_id: str | None,
    *,
    stop: bool,
    turn_id: str | None = None,
    before_entry_id: str | None = None,
) -> list[ManagedProcessV1]:
    """Clear the session's running background processes out of the operation's way.

    Refuses the operation while any runs, unless ``stop``: then each is
    stopped, and the processes come back in their terminal state. Stopping
    cannot be undone, so nothing is stopped for an operation that other
    unfinished work or an unknown ``entry_id`` would refuse anyway.
    """
    runtime = session._runtime_for_host()
    runtime_state = runtime.runtime_state
    running = _running_processes(runtime_state)
    if not running:
        return []
    _refuse_what_stopping_would_not_lift(
        runtime, operation, entry_id, turn_id=turn_id, before_entry_id=before_entry_id
    )
    if not stop:
        them = "it" if len(running) == 1 else "them"
        raise HarnessBackgroundProcessesRunningError(
            _unsettled_session_message(
                operation,
                runtime_state.unsettled_work(),
                advice=f"Stop {them} to {operation} now, or try again later.",
            ),
            [(process.process_id, process.command) for process in running],
        )
    return await runtime.stop_background_processes_quietly([
        process.process_id for process in running
    ])


async def _stop_or_refuse_before_fork(
    source: UnifiedHarnessSessionBackend,
    entry_id: str | None,
    *,
    include_entry: bool,
    running_processes: Literal["keep", "refuse", "stop"],
    turn_id: str | None = None,
    before_entry_id: str | None = None,
) -> list[ManagedProcessV1]:
    """Clear the source's running processes out of the fork's way.

    Returns the processes to announce to the fork as stopped by a rewind:
    those stopped now, and those an earlier rewind of the source stopped
    without the model hearing of it yet, when the fork's history keeps their
    start.
    """
    stopped = (
        []
        if running_processes == "keep"
        else await _stop_or_refuse_running_processes(
            source,
            "fork",
            entry_id,
            stop=running_processes == "stop",
            turn_id=turn_id,
            before_entry_id=before_entry_id,
        )
    )
    runtime = source._runtime_for_host()
    public_entries = runtime.projection.history.entries
    cut = public_fork_cut(
        public_entries,
        entry_id,
        include_entry=include_entry,
        turn_id=turn_id,
        before_entry_id=before_entry_id,
    )
    return processes_started_before(
        _unique_processes([*stopped, *runtime.rewind_stops_awaiting_model()]),
        public_entries,
        cut,
    )


def _unique_processes(processes: Sequence[ManagedProcessV1]) -> list[ManagedProcessV1]:
    return list({process.process_id: process for process in processes}.values())


def _without_interop_metadata(value: JsonValue) -> JsonValue:
    """Remove Runtime-only metadata before feeding imported history to Core."""
    if isinstance(value, list):
        return [_without_interop_metadata(item) for item in value]
    if isinstance(value, dict):
        return {
            key: _without_interop_metadata(item)
            for key, item in value.items()
            if key != "_meta"
        }
    return value


def _integration_tool_groups(
    base: RustHarnessCapabilitySet,
    *,
    mcp_snapshot: MCPRouteSnapshot | None,
    connector_snapshot: ConnectorRouteSnapshot | None,
) -> list[RustToolGroupDefinition]:
    mcp_groups = (
        [
            RustToolGroupDefinition(
                name=group.name,
                description=group.description,
                tools=[
                    RustProvidedToolDefinition(
                        name=tool.programmatic_name,
                        description=tool.description,
                        input_schema=tool.input_schema,
                        output_schema=tool.output_schema,
                        exposure="programmatic",
                    )
                    for tool in group.tools
                ],
            )
            for group in mcp_snapshot.groups
        ]
        if mcp_snapshot is not None
        else []
    )
    connector_groups = (
        [
            RustToolGroupDefinition(
                name=group.name,
                description=group.description,
                tools=[
                    RustProvidedToolDefinition(
                        name=tool.programmatic_name,
                        description=tool.description,
                        input_schema=tool.input_schema,
                        output_schema=None,
                        exposure="programmatic",
                    )
                    for tool in group.tools
                ],
            )
            for group in connector_snapshot.groups
        ]
        if connector_snapshot is not None
        else []
    )
    return [*base.tool_groups, *mcp_groups, *connector_groups]


def _merge_integration_capabilities(
    base: RustHarnessCapabilitySet,
    *,
    mcp_snapshot: MCPRouteSnapshot | None,
    connector_snapshot: ConnectorRouteSnapshot | None,
) -> RustHarnessCapabilitySet:
    return base.model_copy(
        update={
            "tool_groups": _integration_tool_groups(
                base, mcp_snapshot=mcp_snapshot, connector_snapshot=connector_snapshot
            )
        },
        deep=True,
    )


def _own_tool_groups(
    base: RustHarnessCapabilitySet,
    mcp_runtime: MCPRuntime | None,
    connector_runtime: ConnectorRuntime | None,
) -> Callable[[], list[RustToolGroupDefinition]]:
    """A Session's tool groups as its integrations offer them now, none declared."""
    return lambda: _integration_tool_groups(
        base,
        mcp_snapshot=mcp_runtime.snapshot if mcp_runtime is not None else None,
        connector_snapshot=(
            connector_runtime.snapshot if connector_runtime is not None else None
        ),
    )


def _integration_group_names(
    mcp_runtime: MCPRuntime | None, connector_runtime: ConnectorRuntime | None
) -> Callable[[], frozenset[str]]:
    """The names of a Session's MCP and connector groups as they are now."""

    def names() -> frozenset[str]:
        mcp = mcp_runtime.snapshot if mcp_runtime is not None else None
        connector = (
            connector_runtime.snapshot if connector_runtime is not None else None
        )
        return frozenset(
            group.name
            for snapshot in (mcp, connector)
            if snapshot is not None
            for group in snapshot.groups
        )

    return names


def _integration_capability_update(
    base: RustHarnessCapabilitySet,
    *,
    mcp_snapshot: Callable[[], MCPRouteSnapshot | None],
    connector_snapshot: Callable[[], ConnectorRouteSnapshot | None],
    declared: SessionClientTools | None = None,
) -> Callable[[RustHarnessCapabilitySet], RustHarnessCapabilitySet]:
    """The update landing one dimension's snapshot beside the other's.

    The other dimension is read when the update runs, under the Runtime's
    lock, not when it is queued: an MCP and a connector change landing
    together at a turn boundary would otherwise each carry the other's
    previous snapshot, and the one landing last would put it back. The groups a
    Session API client declared (``declared``), read then too, replace any
    group of the same name: an MCP or connector group that lands under a
    declared name is left out, with a notice.
    """

    def update(live: RustHarnessCapabilitySet) -> RustHarnessCapabilitySet:
        mcp = mcp_snapshot()
        connector = connector_snapshot()
        groups = _integration_tool_groups(
            base, mcp_snapshot=mcp, connector_snapshot=connector
        )
        if declared is not None:
            declared.notice_integration_clashes(
                frozenset(
                    group.name
                    for snapshot in (mcp, connector)
                    if snapshot is not None
                    for group in snapshot.groups
                )
            )
            groups = declared.over_groups(groups)
        # Compared before copying: a turn boundary re-lands the same groups,
        # and deep-copying hundreds of tools to find that out held the loop.
        if live.tool_groups == groups:
            return live
        return live.model_copy(update={"tool_groups": groups}, deep=True)

    return update


def _has_provided_tool(
    capabilities: RustHarnessCapabilitySet, *, group_name: str, tool_name: str
) -> bool:
    return any(
        group.name == group_name and any(tool.name == tool_name for tool in group.tools)
        for group in capabilities.tool_groups
    )


@dataclass(frozen=True, slots=True)
class _ProvidedToolGroup:
    factory: ProvidedToolExecutorFactory
    # ``None`` keeps ``config.provided_tool_mode``.
    mode: ProvidedToolApproval | None
    # Tool names, within each registered group, hidden from subagents.
    root_only: frozenset[str] = frozenset()


# A child has no human: it puts its question in its result, and its parent answers it.
_ROOT_ONLY_USER_INPUT_ROUTES = frozenset({
    f"{USER_QUESTION_GROUP}.{USER_QUESTION_TOOL}"
})


def _root_only_tool_routes(groups: Mapping[str, _ProvidedToolGroup]) -> frozenset[str]:
    return _ROOT_ONLY_USER_INPUT_ROUTES | frozenset(
        f"{group_name}.{tool_name}"
        for group_name, group in groups.items()
        for tool_name in group.root_only
    )


def _tools_left_out_notice(signal: ToolsLeftOutSignal) -> JsonObject:
    """The notice ``UnifiedHarnessSessionBackend.publish_notice`` publishes for ``signal``."""
    return {
        "type": "notice",
        "level": "warning",
        "message": signal.message,
        "code": TOOL_SCHEMA_NOT_OBJECT,
    }


def _registered_group_names(
    groups: Mapping[str, _ProvidedToolGroup],
    capabilities: RustHarnessCapabilitySet,
    plugins: SessionPluginBinding | None,
) -> frozenset[str]:
    return frozenset(
        group.name
        for group in (
            *capabilities.tool_groups,
            *(
                group
                for plugin in (plugins.definitions if plugins is not None else ())
                for group in plugin.capabilities.tool_groups
            ),
        )
        if group.name in groups
    )


def _session_provided_tool_modes(
    groups: Mapping[str, _ProvidedToolGroup], names: frozenset[str]
) -> dict[str, ProvidedToolApproval]:
    return {name: mode for name in names if (mode := groups[name].mode) is not None}


def _session_provided_tool_executors(
    groups: Mapping[str, _ProvidedToolGroup], names: frozenset[str], session_id: str
) -> dict[str, ProvidedToolExecutor]:
    # Keyed on the factory, not the name, so groups sharing a factory share one
    # executor and so one piece of per-session state.
    built: dict[int, ProvidedToolExecutor] = {}
    executors: dict[str, ProvidedToolExecutor] = {}
    for name in sorted(names):
        factory = groups[name].factory
        executor = built.get(id(factory))
        if executor is None:
            executor = factory(session_id)
            built[id(factory)] = executor
        executors[name] = executor
    return executors


def _executor_for_group(
    groups: Mapping[str, _ProvidedToolGroup],
    executors: dict[str, ProvidedToolExecutor],
    group_name: str,
    session_id: str,
) -> ProvidedToolExecutor | None:
    """The session's executor for ``group_name``, built on the first call that names it.

    The executor map is captured when the session starts or resumes, but a plugin
    enabled mid-session only advertises its group in Core afterwards. The group is
    still Host-registered, so the executor is created on demand and cached in the
    captured map: the factory still runs once per session, and a group sharing a
    factory with an already-built one shares its executor.
    """
    executor = executors.get(group_name)
    if executor is None and group_name in groups:
        factory = groups[group_name].factory
        executor = next(
            (
                existing
                for name, existing in executors.items()
                if groups[name].factory is factory
            ),
            None,
        )
        if executor is None:
            executor = factory(session_id)
        executors[group_name] = executor
    return executor


def _bind_runtime_reads(
    action_adapter: _LocalActionState, runtime: DurableSessionRuntime
) -> None:
    """Let the executor read, at each call, what the Core configuration the Session
    runs now allows: background processes, the program time budget and the image
    limit, which a reconfigure may change.
    """
    action_adapter.configure_background_processes(
        lambda: runtime.runs_background_processes
    )
    action_adapter.configure_program_time_budget(lambda: runtime.program_time_budget_ms)
    action_adapter.configure_image_limit(runtime.image_limit)


def _core_config(session_id: str) -> RustHarnessConfig:
    return RustHarnessConfig(
        task_id=session_id,
        settings=RustHarnessSettings(
            prompts=RustPromptSettings(guidance="stock"),
            turn=RustTurnSettings(),
            context=RustContextSettings(
                compaction=RustDisabledCompactionPolicy(),
                model_facts=default_model_facts(),
            ),
            tools=RustToolSettings(
                programmatic=RustProgrammaticToolSettings(
                    max_effects=128,
                    max_operations=1024,
                    max_elapsed_ms=60000,
                    max_sleep_ms=30000,
                ),
                subagents=RustDisabledRuntimeToolFeature(),
                background_processes=RustDisabledRuntimeToolFeature(),
                file_system=FILE_SYSTEM,
                command_environment=RustUnixCommandEnvironment(),
                large_output=RustDisabledLargeOutputPolicy(),
                bash_timeout=BASH_TIMEOUT,
            ),
        ),
    )


@lru_cache(maxsize=1024)
def _resolved_session_root(storage_root: Path, session_id: str) -> Path:
    # Resolving stats every component; each turn and listed root asks again.
    return (storage_root / "unified" / session_id).expanduser().resolve()


def _default_storage_root() -> Path:
    configured = os.environ.get("MISTRAL_VIBE_SESSION_ROOT")
    if configured:
        return Path(configured).expanduser().resolve()
    return (Path.home() / ".vibe" / "logs" / "session").resolve()


def _stored_sessions_with_process_output(
    unified_root: Path, session_ids: tuple[str, ...]
) -> frozenset[str]:
    """Session IDs that have a ``processes`` entry, one ``lstat`` apiece.

    ``lexists`` rather than ``is_dir`` so a symlink or a regular file still routes
    the Session down the full path, where ``_require_real_directory`` and
    ``_require_safe_process_path`` reject it exactly as they do today.
    """
    return frozenset(
        session_id
        for session_id in session_ids
        if os.path.lexists(unified_root / session_id / "processes")
    )


# Every app-server channel runs a Host of its own over the same store, so the
# measurement is shared by storage root rather than walked again by each Host.
_PROCESS_OUTPUT_MEASUREMENTS: dict[Path, _ProcessOutputMeasurement] = {}
# The walk running for each storage root, with what it found and the output this
# process had written when it started. Other callers await it rather than block
# a worker thread each while it runs.
_PROCESS_OUTPUT_WALKS: dict[
    Path, tuple[concurrent.futures.Future[int | None], int]
] = {}
_PROCESS_OUTPUT_LOCK = threading.Lock()


async def _process_output_may_exceed_target(
    storage_root: Path, written_bytes: int, now: float
) -> bool:
    with _PROCESS_OUTPUT_LOCK:
        measurement = _PROCESS_OUTPUT_MEASUREMENTS.get(storage_root)
        if (
            measurement is not None
            and (verdict := measurement.may_exceed_target(written_bytes, now))
            is not None
        ):
            return verdict
        starts_walk = storage_root not in _PROCESS_OUTPUT_WALKS
        if starts_walk:
            _PROCESS_OUTPUT_WALKS[storage_root] = (
                concurrent.futures.Future(),
                written_bytes,
            )
        walk, walk_written_bytes = _PROCESS_OUTPUT_WALKS[storage_root]
    if starts_walk:
        # Submitted at once and finished by its own thread, so a caller
        # cancelled before the walk ends loses nothing for the others.
        try:
            job = asyncio.get_running_loop().run_in_executor(
                None, _walk_process_output, storage_root, walk, written_bytes, now
            )
        except BaseException as exc:
            # A caller that joined meanwhile gets this error too; its next
            # call walks again.
            _end_process_output_walk(storage_root, walk, exc)
            raise
        job.add_done_callback(
            lambda done: (
                done.cancelled()
                and _end_process_output_walk(
                    storage_root, walk, asyncio.CancelledError()
                )
            )
        )
    # Shielded: a waiter's cancel must not cancel the walk others wait for.
    stored_bytes = await asyncio.shield(asyncio.wrap_future(walk))
    verdict = _ProcessOutputMeasurement(
        storage_root=storage_root,
        state=_output_state(stored_bytes),
        written_bytes_before=walk_written_bytes,
        measured_at=now,
    ).may_exceed_target(written_bytes, now)
    # None: this caller's own writes since the walk may cross the target, which
    # only the sweep's lease-holding count settles.
    return verdict is not False


def _walk_process_output(
    storage_root: Path,
    walk: concurrent.futures.Future[int | None],
    written_bytes: int,
    now: float,
) -> None:
    try:
        stored_bytes = _process_output_bytes_within_target(storage_root / "unified")
    except BaseException as exc:
        # Raised to every caller through the walk, not again in this thread.
        _end_process_output_walk(storage_root, walk, exc)
        return
    with _PROCESS_OUTPUT_LOCK:
        _store_measurement(
            _ProcessOutputMeasurement(
                storage_root=storage_root,
                state=_output_state(stored_bytes),
                written_bytes_before=written_bytes,
                measured_at=now,
            )
        )
        _PROCESS_OUTPUT_WALKS.pop(storage_root, None)
    walk.set_result(stored_bytes)


def _store_measurement(measurement: _ProcessOutputMeasurement) -> None:
    """Keep the newer of the stored measurement and this one; call under the lock.

    A walk and a sweep each date their measurement from their start, and either
    may end after the other began. ``measured_at`` both starts the trust window
    and orders results, so a sweep's record can lose to a walk that overlapped
    it; that costs at most one more sweep, a rare cost that does not justify a
    second ordering field.
    """
    stored = _PROCESS_OUTPUT_MEASUREMENTS.get(measurement.storage_root)
    if stored is None or stored.measured_at <= measurement.measured_at:
        _PROCESS_OUTPUT_MEASUREMENTS[measurement.storage_root] = measurement


def _end_process_output_walk(
    storage_root: Path, walk: concurrent.futures.Future[int | None], exc: BaseException
) -> None:
    with _PROCESS_OUTPUT_LOCK:
        if _PROCESS_OUTPUT_WALKS.get(storage_root, (None, 0))[0] is walk:
            del _PROCESS_OUTPUT_WALKS[storage_root]
    if not walk.done():
        walk.set_exception(exc)


def _process_output_bytes_within_target(unified_root: Path) -> int | None:
    # Must never undercount what the sweep measures, since it takes no lease.
    session_ids = _stored_session_ids(unified_root)
    total = 0
    for session_id in _stored_sessions_with_process_output(unified_root, session_ids):
        processes_root = unified_root / session_id / "processes"
        if processes_root.is_symlink() or not processes_root.is_dir():
            return None
        for directory, _subdirectories, files in os.walk(processes_root):
            for name in files:
                with suppress(OSError):
                    total += os.lstat(os.path.join(directory, name)).st_size
            if total > _PROCESS_OUTPUT_TARGET_BYTES:
                return None
    return total


def _stored_session_ids(unified_root: Path) -> tuple[str, ...]:
    if not unified_root.is_dir() or unified_root.is_symlink():
        return ()
    return tuple(
        sorted(
            path.name
            for path in unified_root.iterdir()
            if path.is_dir() and not path.is_symlink() and (path / "CURRENT").is_file()
        )
    )


def _now_milliseconds() -> int:
    return int(time.time() * 1000)


def _timestamp() -> str:
    milliseconds = _now_milliseconds()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(milliseconds / 1000)) + (
        f".{milliseconds % 1000:03d}Z"
    )


__all__ = [
    "ExternalCommittedHistory",
    "HarnessSessionForkResult",
    "HarnessSessionListItem",
    "HarnessSessionListResult",
    "HarnessSessionReadResult",
    "LegacyImportSource",
    "LegacySessionReference",
    "LegacySourceLoader",
    "LegacySourceResolver",
    "UnifiedHarnessSessionBackendHost",
    "create_harness_host",
]


def _declares_client_tools(config: LocalRuntimeAdapterConfig | None) -> bool:
    """Whether a Session API client may declare tools on a session of ``config``."""
    return config is not None and config.session_api


def _asks_user_question(action: RustProvidedToolCallAction) -> bool:
    return (
        action.call.group_name == USER_QUESTION_GROUP
        and action.call.tool_name == USER_QUESTION_TOOL
    )


def _client_answers(
    client_tools: SessionClientTools,
    action: RustProvidedToolCallAction,
    config: LocalRuntimeAdapterConfig | None,
) -> bool:
    """Whether the Session API client answers ``action`` as a ``client_tool``.

    A client answers the groups it declared. On a Session the Session API
    serves, it also answers the user question even before it declares the
    group: a Turn can resume before the client's declaration is written.
    """
    return client_tools.serves(action.call.group_name) or (
        _declares_client_tools(config) and _asks_user_question(action)
    )


def _saved_client_tool_groups(
    stored: StoredSession, publish_event: Callable[[JsonObject], None]
) -> tuple[RustToolGroupDefinition, ...]:
    """The tool groups the Session's saved Session API configuration declares.

    Tools this build cannot read, such as ones a later build wrote, are not
    offered, and a warning notice says so: ``config/read`` still reads them back
    as written, so a client that writes them again learns whether they apply.
    """
    facts = stored.projection_state.session_api
    if facts is None or not facts.agent_config:
        return ()
    # Imported here: a process the Session API does not serve never loads it.
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        AgentHarnessState,
    )

    try:
        tools = AgentHarnessState.model_validate(facts.agent_config).tools
        return tuple(tool_groups_from_definitions(tools))
    except ValueError as unreadable:
        logger.warning(
            "Ignoring the declared tools of an unreadable saved configuration",
            extra={"session_id": stored.manifest.session_id},
            exc_info=True,
        )
        publish_event({
            "type": "notice",
            "level": "warning",
            "message": (
                "The tools declared for this Session cannot be offered by this "
                f"version and are left out: {unreadable}"
            ),
            "code": DECLARED_TOOLS_LEFT_OUT,
        })
        return ()
