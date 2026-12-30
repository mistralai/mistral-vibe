"""The target runtime's Sessions of one store (``mistralai.vibe.harness``).

Each Session uses the usual ``unified/<id>/`` folder and keeps the runtime's
files in ``target/``; so does each of its subagents. Sessions have file tools,
host ``bash``, background processes, skills, subagents (plain ones and the
agents folders' agent types), MCP servers (``_target_mcp``) and Mistral
connectors (``_target_connectors``) that the app server runs; no hooks or
plugins. Each
Session's model and tool facts reach the app server in process
(``_target_observations``), and so do its GenAI spans when the user turns them
on (``_target_genai_spans``). Importing this module loads the target runtime,
so ``TargetRuntimeHost`` imports it lazily.
"""

from __future__ import annotations

import asyncio
from contextlib import (
    AsyncExitStack,
    asynccontextmanager,
    contextmanager,
    nullcontext,
    suppress,
)
from dataclasses import dataclass, field, replace
from datetime import timedelta
from functools import partial
import os
from pathlib import Path
import shutil
import sys
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Never, cast
from urllib.parse import unquote

from mistralai.vibe.harness import sandbox_helpers
from mistralai.vibe.harness.app_server.session import (
    BashTimeout,
    HookDefinition,
    PermissionPolicy,
    SubagentPolicy,
    procedures as target_procedures,
)

if TYPE_CHECKING:
    from mistralai.vibe.harness.app_server.session import (
        AgentConfig,
        SubagentBuiltinsConfig,
        SubagentConfig,
    )
else:
    try:
        from mistralai.vibe.harness.app_server.session import (
            AgentHarnessState as AgentConfig,
            SubagentBuiltinsHarnessState as SubagentBuiltinsConfig,
            SubagentHarnessState as SubagentConfig,
        )
    except ImportError:  # mistralai-vibe-harness < 0.2.0
        from mistralai.vibe.harness.app_server.session import (
            AgentConfig,
            SubagentBuiltinsConfig,
            SubagentConfig,
        )
from mistralai.vibe.harness.app_server.session.local import (
    LocalManagerAttachment,
    LocalSessionClosedError,
    LocalSessionProcedureError,
    LocalSessionTransport,
)
from mistralai.vibe.harness.app_server.session.local_manager import (
    LocalSessionBinding,
    LocalSessionManager,
    LocalSessionWorkspace,
)
from mistralai.vibe.harness.app_server.session.local_record import (
    LocalSessionBindingContext,
    LocalSessionRecord,
)
from mistralai.vibe.harness.app_server.session.local_saved import (
    SavedSessionsPolicy,
    with_committed_config,
)
from mistralai.vibe.harness.app_server.session.local_store import (
    LocalSessionFiles,
    load_fresh_summary,
    saved_snapshot_stat,
)
from mistralai.vibe.harness.app_server.session.models import (
    CancelledTermination,
    ListPageRequest,
    MaterializedSkillDefinition,
    McpHostSourceConfiguration,
    McpHttpSourceConfiguration,
    NoticeEvent as TargetNoticeEvent,
    Page,
    PageRequest,
    Session as CatalogSession,
    ToolDefinition,
    TurnState,
)

if TYPE_CHECKING:
    from mistralai.vibe.harness.app_server.session.models import PartialAgentConfig
else:
    try:
        from mistralai.vibe.harness.app_server.session.models import (
            PartialAgentHarnessState as PartialAgentConfig,
        )
    except ImportError:  # mistralai-vibe-harness < 0.2.0
        from mistralai.vibe.harness.app_server.session.models import PartialAgentConfig
from mistralai.vibe.harness.app_server.session.models.configuration import (
    calculate_skill_catalog_fingerprint,
)
from mistralai.vibe.harness.app_server.session.models.history import (
    HistoryEntry,
    MessageHistoryEntry,
)
from mistralai.vibe.harness.app_server.session.transport import SessionTurnConflictError
from mistralai.vibe.harness.core import protocol as core_protocol
from mistralai.vibe.harness.runtime import capabilities as caps
from mistralai.vibe.harness.runtime.agents.child_operations.state import (
    has_pending_child_operations,
)
from mistralai.vibe.harness.runtime.agents.control_plane import (
    SESSION_UNREADABLE,
    SessionControlPlaneError,
)
from mistralai.vibe.harness.runtime.agents.models import (
    FailedChild,
    IdleChild,
    ProvisioningChild,
    RunningChild,
)
from mistralai.vibe.harness.runtime.capabilities import (
    CallbackRegistration,
    CapabilityBindingReference,
    CapabilityRegistration,
    CapabilityRegistrationRegistry,
    CapabilitySourceNotFoundError,
)
from mistralai.vibe.harness.runtime.capabilities.plugins.mcp import (
    McpCapabilityHost,
    McpSourceUnavailableError,
)
from mistralai.vibe.harness.runtime.capabilities.plugins.mistral_connectors import (
    MistralConnectorHost,
)
from mistralai.vibe.harness.runtime.capabilities.registrations import (
    CallableRegistration,
)
from mistralai.vibe.harness.runtime.capabilities.skills import (
    MAX_SKILL_MARKDOWN_BYTES,
    RegistrySkillContent,
    RegistrySkillPin,
    RegistrySkillSource,
    SkillReadRequest,
    SkillVerificationRequest,
    SkillWriteRequest,
)
from mistralai.vibe.harness.runtime.completion import credentials as target_credentials
from mistralai.vibe.harness.runtime.completion.budget import CompletionBudgetStop
from mistralai.vibe.harness.runtime.completion.config import (
    MistralCompletionConfig,
    VertexAnthropicCompletionConfig,
    completion_config_type,
    parse_completion_config,
)
from mistralai.vibe.harness.runtime.hosts.local import (
    LOCAL_PROCESS_WAIT_SLICE_MS,
    LocalBackgroundProcessTransport,
)
from mistralai.vibe.harness.runtime.hosts.local.journal import JsonFileSessionJournal
from mistralai.vibe.harness.runtime.observability import fan_out
from mistralai.vibe.harness.runtime.process_transport import (
    TransportBackgroundProcessGateway,
)
from mistralai.vibe.harness.runtime.processes import BackgroundProcessOperationError
from mistralai.vibe.harness.runtime.session.definition import SessionDefinition
from mistralai.vibe.harness.runtime.session.processes import BackgroundProcessSupervisor
from mistralai.vibe.harness.runtime.session.rewind import (
    RewindRefusedError,
    plan_rewind,
)
from mistralai.vibe.harness.runtime.session.state import RuntimeSessionState
from mistralai.vibe.harness.runtime.tools.handler import BuiltinToolHandler
from mistralai.vibe.harness.runtime.tools.models import (
    ToolExecutionResult,
    ToolExecutionResultAdapter,
)
from mistralai.vibe.harness.runtime.tools.processes import (
    BackgroundProcessToolHandler,
    build_background_process_tool_handlers,
)
from mistralai.vibe.harness.runtime.tools.sandbox import (
    SandboxToolHandler,
    SandboxToolRequest,
    StopOutcome,
    build_sandbox_tool_handlers,
)
from pydantic import JsonValue

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    MaterializedSkillDefinition as RunningMaterializedSkill,
    NoticeEvent as RunningNoticeEvent,
)
from mistralai_vibe_local_harness.vibe import (
    HarnessConfigurationRejectedError,
    HarnessForkEntryNotFoundError,
    HarnessSessionBusyError,
    HarnessSessionExistsError,
    HarnessTurnConflictError,
    ProviderAuthRequired,
    with_shell_guidance,
)
from mistralai_vibe_local_harness.vibe._errors import HarnessSessionNotFoundError
from mistralai_vibe_local_harness.vibe._session_id import generate_fork_session_id
from mistralai_vibe_local_harness.vibe.plugins import (
    SessionPluginBinder,
    SessionPluginBinding,
    empty_plugin_binding,
)
from vibe.app_server import _target_bash_runner
from vibe.app_server._client_hooks import (
    CLEARED_POST_TOOL_ERROR,
    ClientHookErrorPolicy,
    ClientHookOutcomeSink,
    parse_client_hook_error_policy,
)
from vibe.app_server._execution import log_failure, raise_if_cancelled, run_to_the_end
from vibe.app_server._harness_errors import raise_session_backend_error
from vibe.app_server._host_effect_rows import kept_by_fork
from vibe.app_server._lease_wait import (
    _MAINTENANCE_LEASE,
    _MAINTENANCE_LEASE_RETRY_SECONDS,
    _acquire_lease,
    _maintenance_pass,
)
from vibe.app_server._plugins import AgentTypesCache
from vibe.app_server._provided_tools import USER_QUESTION_GROUP, VIBE_TOOL_GROUP
from vibe.app_server._runtime_host_port import (
    TARGET_JOURNAL,
    OpenedSession,
    OpenRequest,
    RuntimeHost,
    session_folder_exists,
    target_unsupported,
)
from vibe.app_server._session_api_commands import SessionApiCommands, TargetModelWrite
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._session_data_store import SessionDataStore
from vibe.app_server._target_connectors import TargetSessionConnectors
from vibe.app_server._target_genai_spans import TargetGenAISpans
from vibe.app_server._target_hooks import (
    TargetHookEnv,
    persist_hook_notice,
    resolve_target_hook_callable,
    target_hook_definitions,
)
from vibe.app_server._target_mcp import TargetSessionMCP
from vibe.app_server._target_observations import (
    TargetObservationQueue,
    TargetObservations,
)
from vibe.app_server._target_recovery import (
    TargetRecoveryTracker,
    UnreadableChildReason,
    read_owner,
    write_owner,
)
from vibe.app_server._target_runtime_session import (
    TargetRuntimeSession,
    model_change_refusal,
    read_snapshot,
    retry_legacy_host_collision,
)
from vibe.app_server._target_saved_outputs import (
    SessionSavedOutputs,
    saved_outputs_dir,
    target_large_output_policy,
)
from vibe.app_server._target_session_errors import (
    approval_transport,
    fork_refusals,
    process_control_refusals,
    raise_rewind_rejected,
    session_refusals,
    target_refusals,
)
from vibe.app_server._target_session_pins import (
    TargetSessionPins,
    copy_session_record,
    copy_target_pins,
    copy_target_plugin_lock,
    evict_target_pins_cache,
    read_target_plugin_lock,
    write_target_plugin_lock,
)
from vibe.app_server._target_session_transport import TargetSessionApiTransport
from vibe.app_server._target_tail_reads import (
    ColdEntries,
    cold_of,
    load_reopen_snapshot,
    load_reopen_state,
    manager_residency_kwargs,
    retired_error,
)
from vibe.app_server._time import now_ms
from vibe.app_server._tool_bridge import probe_optional_tool_groups
from vibe.app_server._vertex_credentials import (
    GOOGLE_TOKEN_CREDENTIAL,
    target_vertex_refusal,
)
from vibe.app_server.approvals import TARGET_PERMISSION_POLICY
from vibe.app_server.models import ConfigIssue
from vibe.app_server.protocol import ProtocolErrorCode
from vibe.core.llm.completion_budget import (
    CompletionPrice,
    CompletionSpendBudget,
    CompletionTokens,
)
from vibe.core.plugins import plugin_skill_runtime_path
from vibe.core.session.session_lease import SessionLease, SessionLeaseBusy
from vibe.core.types import Backend
from vibe.observability.logging import logger
from vibe.utils.env_names import names_ignore_case
from vibe.utils.io import FileSignature, file_signature
from vibe.utils.platform import CommandEnvironmentMode, host_command_environment_mode
from vibe.utils.session_environment import credential_variables, fallback_cwd

if TYPE_CHECKING:
    from collections.abc import (
        AsyncIterator,
        Awaitable,
        Callable,
        Iterable,
        Iterator,
        Mapping,
        Sequence,
        Set as AbstractSet,
    )

    from mistralai.vibe.harness.app_server.session.local_store import (
        LocalSessionSnapshot,
    )
    from mistralai.vibe.harness.app_server.session.models.base import SessionModel
    from mistralai.vibe.harness.runtime.capabilities import (
        MistralConnectorConfiguration,
    )
    from mistralai.vibe.harness.runtime.capabilities.models import (
        McpSourceConfiguration,
        McpToolCallResult,
        McpToolCatalog,
    )
    from mistralai.vibe.harness.runtime.capabilities.plugins.mcp import (
        McpToolCallRequest,
    )
    from mistralai.vibe.harness.runtime.capabilities.plugins.mistral_connectors import (
        MistralConnectorHostListing,
    )
    from mistralai.vibe.harness.runtime.completion.config import CompletionConfig
    from mistralai.vibe.harness.runtime.completion.models import CompletionUsage

    from mistralai_vibe_local_harness.protocol import RustSkillDefinition
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        AgentHarnessState as RunningAgentHarnessState,
        ToolDefinition as LocalToolDefinition,
    )
    from mistralai_vibe_local_harness.session_protocol import SessionSnapshot
    from mistralai_vibe_local_harness.vibe import (
        LocalModelRoute,
        LocalRuntimeAdapterConfig,
        ProviderCredentialProvider,
        SessionConfig,
    )
    from mistralai_vibe_local_harness.vibe._storage import PluginLockV1
    from mistralai_vibe_local_harness.vibe.plugins import (
        DeclaredAgentTypeProfile,
        SessionPluginProjection,
    )
    from vibe.app_server._http_pool import TargetHttpTransportPool
    from vibe.app_server._otel import ProcessOtel
    from vibe.app_server._runtime_session_port import RuntimeSessionPort
    from vibe.app_server._skills import SkillProjection
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedPluginProvider,
        UnifiedSessionContext,
    )
    from vibe.app_server.protocol import ClientHookType
    from vibe.core.config import VibeConfigSchema
    from vibe.core.config.models import ProviderConfig

_PROVIDER = Path("target") / "provider"
"""The name of the provider the Session started with, whose credential it uses."""
_PROCESSES = Path("target") / "processes"
"""The process server's state for the Session's background processes."""
_SNAPSHOT = TARGET_JOURNAL.with_name(f"{TARGET_JOURNAL.stem}.record.json")
_SNAPSHOT_SUMMARY_MAX = 64
_ENTRY_PAGE = 200
"""History entries read per page to find the message a fork copies through."""

_LEFT_TURN_INTERRUPTED = "Interrupted after the app server restarted"
"""As the local runtime names it."""

type ClosedBinding = Callable[[], Awaitable[tuple[str, UnifiedSessionContext | None]]]
"""The folder and context of a Session no open holds, as a resume would bind it.

No context for a read, which calls no model: it sets only the folder a bind
would use, and no credential.
"""

_CATALOG_PAGE = sys.maxsize
"""One page holds them all: each page of ``catalog/list`` reads every saved Session again."""

_APPROVAL_DEADLINE = timedelta(hours=24)
"""How long an approval waits before the call fails; the runtime needs a limit."""

# How long an open waits for a maintenance pass before it refuses the Session
# as busy; a pass is brief.
_MAINTENANCE_WAIT_SECONDS = 5.0

# Non-Mistral ``api_style`` to the target's completion type. ``reasoning``
# speaks Mistral's chat API (thinking chunks) at another endpoint.
_COMPLETION_TYPES = {
    "reasoning": "mistral",
    "openai": "openai",
    "openai-responses": "openai_responses",
    "anthropic": "anthropic",
    "vertex-anthropic": "vertex_anthropic",
}
# As the local runtime's Responses adapter: other models (gpt-5, the o-series)
# refuse a temperature.
_RESPONSES_SAMPLED_MODELS = ("gpt-4", "gpt-3.5")


class TargetSessionStore:
    """The target runtime's Sessions in one store's ``unified/`` folder."""

    def __init__(
        self,
        host: RuntimeHost,
        sessions: Path,
        *,
        http_transport_pool: TargetHttpTransportPool | None = None,
        otel: ProcessOtel | None = None,
    ) -> None:
        self._host = host
        self._sessions = sessions
        self._observations = TargetObservations()
        self._genai_spans = TargetGenAISpans(
            self._config, roots=self._observations.root_of, otel=otel
        )
        self._recovery = TargetRecoveryTracker(
            self._sessions, local_live=self.local_live_session_ids
        )
        self._http_transport_pool = http_transport_pool
        self._manager = self._new_manager()
        self._session_locks: dict[str, _SessionLock] = {}
        # Vibe's lease of each Session open here, as the local runtime takes it:
        # Desktop shows the Session open elsewhere, and other processes'
        # housekeeping leaves it alone. Held while the Session is in ``_open``,
        # and after its last open closes until its deferred unload ends.
        self._leases: dict[str, SessionLease] = {}
        # The writes to a closed Session's files that hold its lease, lent
        # from ``_leases`` (``borrow_lease``): the lease stays until the last
        # one gives it back, and an open here waits for that, up to
        # ``_MAINTENANCE_WAIT_SECONDS``, then is refused as busy.
        self._lent: dict[str, _LentLease] = {}
        self._open_stack: dict[str, list[_OpenRecord]] = {}
        self._open: dict[str, _OpenState] = {}
        self._transports: dict[str, set[TargetSessionApiTransport]] = {}
        self._runtime: dict[str, _RuntimeState] = {}
        self._bound: dict[str, _BoundConfig] = {}
        # The records a start saves, which outlive a cancelled start: a delete
        # and the close wait for them.
        self._start_records: dict[str, asyncio.Future[None]] = {}
        self._deferred_unloads: dict[str, asyncio.Task[None]] = {}
        self._ever_had_client_hooks: set[str] = set()
        self._titles_before_start: dict[str, str] = {}
        self._archives_before_start: dict[str, bool] = {}
        self._owners_before_start: dict[str, JsonValue] = {}
        # Set while closed renames, archives or previews bind a Session no
        # open holds; an open's own folder (``_open``) comes first.
        self._closed_calls: dict[str, _ClosedCalls] = {}
        self._snapshot_summaries: dict[str, _SavedSnapshotSummary] = {}

    @asynccontextmanager
    async def _session_lock(self, session_id: str) -> AsyncIterator[None]:
        entry = self._session_locks.get(session_id)
        if entry is None:
            entry = self._session_locks[session_id] = _SessionLock()
        entry.waiters += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.waiters -= 1
            if entry.waiters == 0 and self._session_locks.get(session_id) is entry:
                del self._session_locks[session_id]

    def _require_unowned(self, session_id: str, owner: object | None) -> None:
        existing = self._open.get(session_id)
        if existing is not None and (owner is None or existing.owner is not owner):
            raise SessionBackendError(
                ProtocolErrorCode.CONFLICT,
                f"Session is already open: {session_id}",
                {"harnessCode": "session_busy"},
                expected=True,
            )

    def local_live_session_ids(self) -> set[str]:
        return {*self._open, *self._leases, *self._manager.listed_session_ids()}

    def open_turns_snapshot(self) -> dict[str, str | None]:
        return {
            sid: self.active_turn_id(sid)
            for sid in self._open
            if any(r.transport is not None for r in self._open_stack.get(sid, ()))
        }

    async def stamp_owner(
        self, session_id: str, owner: JsonValue, *, only_unstamped: bool = False
    ) -> bool:
        session_root = self._sessions / session_id
        if owner is None:
            if not only_unstamped:
                self._owners_before_start.pop(session_id, None)
                if await asyncio.to_thread((session_root / TARGET_JOURNAL).is_file):
                    await asyncio.to_thread(write_owner, session_root, None)
            return False
        if not await asyncio.to_thread((session_root / TARGET_JOURNAL).is_file):
            if only_unstamped:
                return self._owners_before_start.get(session_id) == owner
            self._owners_before_start[session_id] = owner
            return True
        if only_unstamped:
            current = await asyncio.to_thread(read_owner, session_root)
            if current is not None:
                return current == owner
        self._owners_before_start.pop(session_id, None)
        await asyncio.to_thread(write_owner, session_root, owner)
        return True

    async def _flush_held_owner(self, session_id: str) -> None:
        if (owner := self._owners_before_start.get(session_id)) is not None:
            await asyncio.to_thread(write_owner, self._sessions / session_id, owner)
            self._owners_before_start.pop(session_id, None)

    async def _left_turn_owned_by_other(
        self, session_id: str, request: OpenRequest
    ) -> bool:
        if request.client_owner is None or request.interrupt_left_turn:
            return False
        stamped = await asyncio.to_thread(read_owner, self._sessions / session_id)
        if stamped is None or stamped == request.client_owner:
            return False
        left = await self._recovery.saved_left_turns(session_id)
        return bool(left) and not (
            request.interrupt_unrecoverable_left_turn
            and await self._recovery.is_exhausted(left)
        )

    async def open(
        self, session_id: str, request: OpenRequest, *, create: bool
    ) -> OpenedSession:
        deadline = asyncio.get_running_loop().time() + _MAINTENANCE_WAIT_SECONDS
        while True:
            await self._wait_for_lent_lease(session_id, deadline)
            async with self._session_lock(session_id):
                # Lent again before this open took the lock: wait for that
                # write too, within the same bound.
                if (
                    session_id in self._lent
                    and asyncio.get_running_loop().time() < deadline
                ):
                    continue
                # A new Session under the ID of one held here (open, or kept loaded
                # until its deferred unload): its lease is ours.
                if create and session_id in self._leases:
                    raise_session_backend_error(HarnessSessionBusyError(session_id))
                # A write that borrowed the lease still holds it after the wait:
                # refused as the lease would refuse it.
                if session_id in self._lent:
                    _raise_busy(SessionLeaseBusy(session_id, os.getpid()))
                try:
                    await self._take_lease(session_id)
                    # Again under the lease: a holder may have saved it meanwhile.
                    if create and await asyncio.to_thread(
                        session_folder_exists, str(self._sessions.parent), session_id
                    ):
                        raise_session_backend_error(
                            HarnessSessionExistsError(session_id)
                        )
                    return await self._open_locked(session_id, request, create=create)
                finally:
                    await self._release_lease_if_closed(session_id)

    async def _take_lease(self, session_id: str) -> None:
        """Take Vibe's lease of ``session_id`` unless this store keeps it: an
        open here, or a deferred unload, holds it.

        Refuses a Session another process holds as the local runtime does, with
        the holder's process, before the runtime's own lock would.
        """
        if session_id in self._leases:
            return
        # The store's root, whose ``active/`` folder the local runtime's
        # leases and their readers use.
        root = self._sessions.parent
        lease = SessionLease(root, session_id)
        try:
            await _acquire_lease(lease)
        except SessionLeaseBusy as busy:
            # As the local runtime does: a maintenance pass holds a Session's
            # lease for a moment under its own lease, so wait it out and try
            # once more. The wait is bounded: this open holds the Session's
            # store lock, which a holder of the maintenance lease may wait on.
            maintenance = SessionLease(root, _MAINTENANCE_LEASE)
            deadline = asyncio.get_running_loop().time() + _MAINTENANCE_WAIT_SECONDS
            while True:
                try:
                    await _acquire_lease(maintenance)
                    break
                except SessionLeaseBusy:
                    if asyncio.get_running_loop().time() >= deadline:
                        _raise_busy(busy)
                    await asyncio.sleep(_MAINTENANCE_LEASE_RETRY_SECONDS)
            try:
                try:
                    await _acquire_lease(lease)
                except SessionLeaseBusy:
                    _raise_busy(busy)
                self._leases[session_id] = lease
            finally:
                await asyncio.to_thread(maintenance.release)
            return
        self._leases[session_id] = lease

    async def _release_lease_if_closed(self, session_id: str) -> None:
        """Release Vibe's lease of a Session no open here holds.

        A Session a deferred unload still keeps loaded keeps its lease: the
        runtime's lock refuses other processes until the unload, which releases
        the lease (``_unload_when_unwatched``). A lent lease stays until the
        last write that borrowed it gives it back (``return_lease``).
        """
        if session_id in self._open or session_id in self._lent:
            return
        pending = self._deferred_unloads.get(session_id)
        if (
            pending is not None
            and not pending.done()
            and pending is not asyncio.current_task()
        ):
            return
        lease = self._leases.pop(session_id, None)
        if lease is not None:
            # Out of ``_leases`` now: a cancellation, such as the store's close
            # cancelling a deferred unload, must not skip the release.
            await run_to_the_end(asyncio.to_thread(lease.release))

    async def borrow_lease(self, session_id: str) -> bool:
        """Lend this process's lease of a closed Session a deferred unload
        keeps loaded here, for a write to its files; ``False`` when the store
        keeps none for it.

        The lease file refuses a second holder even in this process, so such a
        write would read the Session as open in another process. Until the
        write gives it back (``return_lease``), an open here waits for it, up
        to ``_MAINTENANCE_WAIT_SECONDS``, then is refused as busy.
        """
        # Without waiting when the store keeps no such lease and nothing here
        # holds or waits for the Session's lock, as for every Session of
        # another runtime: the write takes the lease file itself. Under that
        # lock, an open, a close or a release may hold the lease file while it
        # is not in ``_leases``: the write waits for it to end.
        if session_id not in self._leases and session_id not in self._session_locks:
            return False
        async with self._session_lock(session_id):
            if session_id in self._open or session_id not in self._leases:
                return False
            self._lent.setdefault(session_id, _LentLease()).writes += 1
            return True

    async def return_lease(self, session_id: str) -> None:
        """Give back a lease ``borrow_lease`` lent; the last one returned goes
        if the deferred unload ended meanwhile.
        """
        async with self._session_lock(session_id):
            lent = self._lent[session_id]
            lent.writes -= 1
            if lent.writes:
                return
            del self._lent[session_id]
            lent.returned.set()
            await self._release_lease_if_closed(session_id)

    async def _wait_for_lent_lease(self, session_id: str, deadline: float) -> None:
        """Wait, until the loop time ``deadline``, for the writes that
        borrowed the Session's lease to give it back.
        """
        lent = self._lent.get(session_id)
        if lent is None:
            return
        with suppress(TimeoutError):
            async with asyncio.timeout_at(deadline):
                await lent.returned.wait()

    async def fork(
        self, source_id: str, request: OpenRequest, *, entry_id: str | None
    ) -> OpenedSession:
        """Fork ``source_id``, then open the fork as a reopen does."""
        async with self._session_lock(source_id):
            forked = await self._fork_source(source_id, request, entry_id=entry_id)
            live_namespaces = self._live_mcp_namespaces(source_id) or None
        fork_id = forked.state.session.id
        try:
            # A cancellation cannot stop the copy's thread: the delete below
            # waits for it, or the copy would write into the deleted folder.
            await run_to_the_end(
                asyncio.to_thread(
                    _copy_started_records,
                    self._sessions / source_id,
                    self._sessions / fork_id,
                    live_namespaces,
                )
            )
            await run_to_the_end(
                log_failure(
                    self._copy_host_effects(source_id, fork_id),
                    f"copy the transcript rows of {source_id} to its fork",
                )
            )
            async with self._session_lock(fork_id):
                await self._unload_session(fork_id)
                try:
                    await self._take_lease(fork_id)
                    return await self._open_locked(
                        fork_id, request, create=False, fresh_fork=True
                    )
                finally:
                    await self._release_lease_if_closed(fork_id)
        except BaseException:
            # No client got the fork, and the caller removes its folder (a
            # new worktree) next: delete it first rather than leave a Session
            # there, even when the caller is cancelled during the delete.
            await self._delete_failed_fork(fork_id)
            raise

    async def _copy_host_effects(self, source_id: str, fork_id: str) -> None:
        """Give the fork the app server's rows of the history it copies."""

        async def keep() -> Callable[[Mapping[str, JsonValue]], bool]:
            turns = await self._turns(fork_id)
            cut_at = max((turn.completed_at or 0 for turn in turns), default=0)
            return kept_by_fork({turn.id for turn in turns}, cut_at)

        await SessionDataStore(self._sessions / source_id).copy_host_effects_to(
            SessionDataStore(self._sessions / fork_id), keep=keep
        )

    async def _turns(self, session_id: str) -> list[TurnState]:
        """Every Turn of ``session_id``, which the shared manager holds."""

        async def turns(page: PageRequest) -> Page[TurnState]:
            return (
                await _catalog_request(
                    self._manager,
                    "app_server/session/turns/list",
                    target_procedures.SessionTurnsListParams(
                        session_id=session_id, page=page
                    ),
                    target_procedures.SessionTurnsListResponse,
                    session_id,
                )
            ).page

        return [turn async for turn in _all_pages(turns)]

    async def _delete_failed_fork(self, fork_id: str) -> None:
        await run_to_the_end(
            log_failure(self.delete(fork_id), f"delete failed fork {fork_id}")
        )

    async def _fork_source(
        self, source_id: str, request: OpenRequest, *, entry_id: str | None
    ) -> target_procedures.SessionForkResponse:
        """Ask the target for the fork, loading a source no client has open."""
        if source_id not in self._open:
            await self._verify_closed_source_has_no_active_client_hooks(source_id)
        attachment = LocalSessionTransport.attach(self._manager)
        forked: target_procedures.SessionForkResponse | None = None
        try:
            with (
                _saved_hook_journal_refusals(source_id, is_subagent=False),
                fork_refusals(source_id, entry_id),
            ):
                after_turn_id = (
                    None
                    if entry_id is None
                    else await _turn_of_user_entry(attachment, source_id, entry_id)
                )
                source_workdir = (
                    await attachment.request(
                        "app_server/session/config/read",
                        target_procedures.ConfigReadParams(session_id=source_id),
                        target_procedures.ConfigReadResponse,
                    )
                ).config.workdir
                # The target changes a Session's instructions only with its
                # folder, as a move does: a fork in its source's folder keeps
                # the source's, as the source does.
                moves = (
                    source_workdir is not None
                    and request.cwd is not None
                    and not await asyncio.to_thread(
                        _same_folder, source_workdir, request.cwd
                    )
                )
                patch = PartialAgentConfig(workdir=request.cwd)
                if moves:
                    patch = PartialAgentConfig(
                        workdir=request.cwd,
                        instructions=(
                            request.derivation.session_config.core.system_instructions
                        ),
                    )
                forked = await attachment.request(
                    "app_server/session/fork",
                    target_procedures.SessionForkParams(
                        source_session_id=source_id,
                        after_turn_id=after_turn_id,
                        agent_config=patch,
                    ),
                    target_procedures.SessionForkResponse,
                )
                return forked
        finally:
            try:
                await attachment.close()
                await self._unload_if_closed(source_id, "a fork")
            except BaseException:
                # The target made the fork, but no caller gets its ID.
                if forked is not None:
                    await self._delete_failed_fork(forked.state.session.id)
                raise

    async def _prepare_open(
        self, session_id: str, request: OpenRequest, *, create: bool
    ) -> tuple[str | None, _TargetCredentials | None]:
        if not create:
            self._require_unowned(session_id, request.owner)
            if session_id not in self._open and await self._left_turn_owned_by_other(
                session_id, request
            ):
                raise_session_backend_error(HarnessSessionBusyError(session_id))
        self._prune_released()
        bound = self._bound.get(session_id)
        provider = (
            None
            if create
            else await asyncio.to_thread(self._started_provider, session_id)
        )
        credentials = self._build_credentials(request.context, provider)
        if (
            not create
            and bound is not None
            and bound.has_credentials != (credentials is not None)
        ):
            if session_id in self._open or not await self._unload_session(session_id):
                raise SessionBackendError(
                    ProtocolErrorCode.CONFLICT,
                    f"Session is already active with different credentials: {session_id}",
                    {"harnessCode": "session_busy"},
                    expected=True,
                )
        return provider, credentials

    async def _open_locked(  # noqa: PLR0914, PLR0915 - one open's state, built in order
        self,
        session_id: str,
        request: OpenRequest,
        *,
        create: bool,
        fresh_fork: bool = False,
    ) -> OpenedSession:
        cwd = request.cwd or str(fallback_cwd())
        # The open's turn limit, read at each bind. 0 sets none, like no limit
        # (Core refuses 0). Locally both fall back to a 1,000 default; target
        # Sessions have no default limit, before and after this one was added.
        turn_limit = request.options.max_turns or None
        provider, credentials = await self._prepare_open(
            session_id, request, create=create
        )

        # Set below; the attribution and the budget read them at each model call.
        opened: TargetRuntimeSession | None = None
        transport: TargetSessionApiTransport | None = None
        saved_message_id: str | None = None
        # A view of the Session still open here keeps its own until this one
        # opens: its running Turn may call the model meanwhile.
        earlier = self._observations.host_context_source(session_id)

        initial_adapter_config = request.derivation.adapter_config
        opened_instructions = request.derivation.core_config.system_instructions

        def derived() -> LocalRuntimeAdapterConfig:
            return initial_adapter_config if opened is None else opened.derived.local

        def attribution() -> dict[str, str]:
            if opened is None and earlier is not None:
                return dict(earlier())
            return _attribution(
                derived(),
                sent_message_id=None if transport is None else transport.message_id,
                saved_message_id=saved_message_id,
            )

        prior_runtime = self._runtime.get(session_id)
        observations = TargetObservationQueue()
        (
            plugin_binder,
            plugin_provider,
            plugin_lock,
        ) = await self._bind_session_plugins(session_id, request, create=create)
        mcp: TargetSessionMCP | None = None
        connectors: TargetSessionConnectors | None = None
        attachment: LocalManagerAttachment | None = None
        initial_context: UnifiedSessionContext | None = None

        async def cleanup() -> None:
            if attachment is not None:
                self._rollback_open_record(session_id, observations, prior_runtime)
            async with AsyncExitStack() as stack:
                if plugin_binder is not None:
                    stack.push_async_callback(
                        self._release_plugin_binder_if_unused, session_id, plugin_binder
                    )
                for resource in (connectors, mcp):
                    if resource is not None:
                        stack.push_async_callback(resource.aclose)
                if attachment is not None:
                    stack.push_async_callback(attachment.close)

        try:
            context = await self._bound_open_context(
                session_id, request.context, plugin_binder, plugin_provider
            )
            mcp = TargetSessionMCP(
                context,
                session_id,
                http_transport_pool=self._http_transport_pool,
                allow_legacy_host_fallback=not create and not fresh_fork,
            )
            context = replace(
                context, mcp_authorization_adapter=mcp.authorization_adapter
            )
            initial_context = context
            connectors = TargetSessionConnectors(
                context,
                session_id,
                # Its model calls send the same: ``completion_metadata`` in ``_bind``.
                lambda: self._completion_metadata(session_id),
                http_transport_pool=self._http_transport_pool,
            )
            pins, saved_mcps, restore_mcp = await self._prepare_resumed_mcp(
                session_id,
                observations=observations,
                mcp=mcp,
                create=create,
                fresh_fork=fresh_fork,
            )
            attachment = await self._admit_open_record(
                session_id,
                request=request,
                cwd=cwd,
                turn_limit=turn_limit,
                credentials=credentials,
                observations=observations,
                attribution=attribution,
                derived=derived,
                # The context of the folder it runs in now: a move replaces it.
                context=lambda: (
                    opened.context
                    if opened is not None
                    else cast("UnifiedSessionContext", initial_context)
                ),
                workspace_roots=lambda: (
                    initial_adapter_config.workspace.roots
                    if opened is None
                    else opened.workspace.roots
                ),
                active_turn_id=lambda: (
                    None if opened is None else opened.active_turn_id
                ),
                live_running_turn_agent=lambda: (
                    None if opened is None else (True, opened.running_turn_agent)
                ),
                prior_runtime=prior_runtime,
                mcp=mcp if restore_mcp is None else None,
                connectors=connectors,
                restore_mcp=restore_mcp,
                pins=pins,
                hooks_ready=create,
            )
        except BaseException:
            await cleanup()
            raise

        ended_left_turn = False
        left_turn: str | None = None
        before_event_id: str | None = None
        opened_at = 0
        reopen_record: LocalSessionRecord | None = None
        verified_children: set[str] = set()
        was_resident = False
        try:
            if not create:
                saved_message_id = await self._saved_message_id(session_id)
                was_resident = session_id in self._manager._sessions.records
                before_event_id = _last_event_id(
                    self._manager._sessions.records.get(session_id)
                )
                opened_at = now_ms()
                interrupt_left, saved_left = await self._recovery.prepare_reopen(
                    session_id,
                    resident=was_resident,
                    interrupt_left_turn=request.interrupt_left_turn,
                    interrupt_unrecoverable_left_turn=(
                        request.interrupt_unrecoverable_left_turn
                    ),
                    before_count=lambda will_interrupt, saved_left: (
                        self._verify_resume_client_hooks_before_reopen(
                            session_id,
                            context,
                            interrupt_left=will_interrupt,
                            saved_left=saved_left,
                            verified_children=verified_children,
                            pins=pins,
                        )
                    ),
                )
                self._mark_open_hooks_ready(
                    session_id, observations, when=not was_resident
                )
                self._record_root_left_turns(session_id, saved_left)
                with _saved_hook_journal_refusals(session_id, is_subagent=False):
                    # Takes the lock, so a Session another process holds fails here.
                    # A reopen from the files ends the left Turns before they
                    # call the model; a Session open here keeps its Turns.
                    async with self._manager.following(
                        session_id,
                        interrupt_left_turns=_LEFT_TURN_INTERRUPTED
                        if interrupt_left
                        else None,
                    ) as record:
                        reopen_record = record
                        self._finish_mcp_restore(session_id, record.agent_config)
                        left_turn = await self._learn_left_turn(
                            attachment, session_id, record=record
                        )
                        reopen_ended = record.state is not None and _ended_since(
                            record.state.turns, opened_at
                        )
                await self._ensure_resident_running_turn_agent(
                    session_id,
                    left_turn if was_resident and not interrupt_left else None,
                    request.context,
                    reopen_record,
                    pins,
                )
                if interrupt_left:
                    # The root's Turn and its subagents' each run on their own:
                    # a root left idle still carries on its subagents' Turns.
                    left_subagent_turns, subagent_ended = (
                        self._learn_left_subagent_turns(
                            session_id, ended_since=opened_at
                        )
                    )
                    ended_left_turn = (
                        await _interrupt_left_turns(
                            attachment,
                            [
                                *([(session_id, left_turn)] if left_turn else []),
                                *left_subagent_turns,
                            ],
                        )
                        or reopen_ended
                        or subagent_ended
                    )
                    await self._recovery.reset(member_ids=(m for m, _ in saved_left))
        except BaseException:
            await cleanup()
            raise
        if create and request.title is not None and request.title.strip():
            self._titles_before_start[session_id] = request.title.strip()
        transport = TargetSessionApiTransport(
            attachment,
            session_id,
            start=(
                (
                    # Called at the first command, once ``transport`` is set.
                    lambda: self._start(
                        attachment,
                        session,
                        cast(TargetSessionApiTransport, transport),
                        opened_in=Path(cwd),
                        opened_instructions=opened_instructions,
                    )
                )
                if create
                else None
            ),
            # A Turn the stopped process left, unless this open ended it.
            running_turn_id=None if ended_left_turn else left_turn,
            pending_title=lambda: self._titles_before_start.get(session_id),
        )
        self._transports.setdefault(session_id, set()).add(transport)
        for record in self._open_stack.get(session_id, ()):
            if record.observations is observations:
                record.transport = transport
        session = TargetRuntimeSession(
            transport,
            cwd=cwd,
            ephemeral=create,
            started_by_session_id=request.started_by_session_id,
            ended_left_turn=ended_left_turn,
            on_shutdown=lambda: self._forget(session_id, observations, transport),
            on_release_plugins=(
                (
                    lambda _binder=plugin_binder: self._release_plugin_binder_if_unused(
                        session_id, _binder
                    )
                )
                if plugin_binder is not None
                else None
            ),
            derived=request.derivation.session_config,
            provider=provider,
            observations=observations,
            pins=pins,
            mcp=mcp,
            connectors=connectors,
            attachments_root=self._sessions / session_id / "attachments",
            workspace_roots=request.derivation.adapter_config.workspace.roots,
            hook_env=lambda: self._root_hook_env(session_id, Path(session.cwd)),
            saved_core_mcps=saved_mcps.keys(),
            data_store=SessionDataStore(self._sessions / session_id),
            running_turn_agent=(
                open_state.saved_running_turn_agent[0]
                if (open_state := self._open.get(session_id)) is not None
                else None
            ),
        )
        session.context = context
        session.move_provider = partial(self._move_provider, session)
        session.relist_mcps = partial(self._relist_mcps, session_id)
        session.set_plugin_lock(plugin_lock)
        if plugin_binder is not None:
            _binder = plugin_binder
            session.read_plugin_info_fn = lambda: _binder.info(session_id=session_id)
        opened = session
        initial_context = None
        commands = _commands(
            session, transport, turn_limit=lambda: self.turn_limit(session_id)
        )
        plugin_session = _PluginSession(
            binder=plugin_binder,
            provider=plugin_provider,
            session=session,
            commands=commands,
        )
        for record in self._open_stack.get(session_id, ()):
            if record.observations is observations:
                record.plugin_session = plugin_session
        if not create:
            try:

                async def _sync_mcps() -> None:
                    self._mark_open_hooks_ready(session_id, observations)
                    w = commands.write_mcps
                    await _sync_resumed_mcps(
                        session, mcp=mcp, pins=pins, saved_mcps=saved_mcps, write_mcps=w
                    )

                # After the plugin bind, so the skills it writes include theirs.
                await self._sync_or_verify_resume_config_after_reopen(
                    attachment,
                    session_id,
                    context,
                    request.derivation.session_config,
                    turn_limit=turn_limit,
                    plugins=(
                        plugin_provider.bound(session_id)
                        if plugin_provider is not None
                        else None
                    )
                    or context.plugins,
                    left_turn=left_turn,
                    ended_left_turn=ended_left_turn,
                    verified_children=verified_children,
                    before_config_write=_sync_mcps,
                )
                self._mark_open_hooks_ready(session_id, observations)
                if session.active_turn_id is None:
                    await connectors.read()
                    await commands.write_connectors(connectors.agent_configuration())
                else:
                    session.mark_capabilities_dirty()
            except BaseException:
                await cleanup()
                raise
        session.reopen_notices = _record_reopen_notices(
            None
            if create
            else (self._manager._sessions.records.get(session_id) or reopen_record),
            since_event_id=before_event_id,
            opened_at=opened_at,
        )

        self.set_turn_limit(session_id, turn_limit)
        return OpenedSession(
            host=self._host, session=session, context=context, commands=commands
        )

    async def _start(
        self,
        attachment: LocalManagerAttachment,
        session: TargetRuntimeSession,
        transport: TargetSessionApiTransport,
        *,
        opened_in: Path,
        opened_instructions: str,
    ) -> str:
        """Start ``session`` in the target; return its start's event ID.

        One moved before its first message starts in the folder it opened in,
        then moves as an open Session does: the runtime records the move in its
        history, and nothing is saved before that first message. One given
        another folder to start in (``TargetRuntimeSession.start_in``) starts
        there instead, as if it had opened there; its start waits until that
        folder is decided (``TargetRuntimeSession.start_after``).
        """
        await session.wait_to_start()
        session_id = session.session_id
        if (named := session.start_folder) is not None:
            opened_in, opened_instructions = named
        # Model and credential come from one config read, at start, in the
        # folder the Session last moved to, if any.
        context, derived = session.context, session.derived
        # Known from here, so a pick of another provider made while it starts
        # is checked (``_written_model``) and moves it once it started
        # (``_write_picks_during_start``).
        session.provider = derived.local.provider
        await session.connectors.read()
        agent_config, started_on = _agent_config(
            context,
            derived,
            workdir=session.cwd,
            mcp=session.mcp,
            connectors=session.connectors,
            plugins=(
                context.plugin_provider.bound(session_id)
                if context.plugin_provider is not None
                else None
            )
            or context.plugins,
        )
        initial_tools = transport.declared_tools
        agent_config = agent_config.model_copy(
            update={"tools": _target_tools(initial_tools)}
        )
        moved = Path(session.cwd) != opened_in
        if moved and not await asyncio.to_thread(Path(session.cwd).is_dir):
            # Refused before it starts, as a start in a missing folder is.
            raise HarnessConfigurationRejectedError(
                f"The folder this Session moved to is gone: {session.cwd}."
                " Move it to another folder to continue."
            )
        started_in = (
            agent_config.model_copy(
                update={"workdir": str(opened_in), "instructions": opened_instructions}
            )
            if moved
            else agent_config
        )
        self._set_credentials(session_id, context, started_on)
        try:
            await session.persist_dropped_mcp_namespaces_before_start(started_in.mcps)
            (
                started,
                started_tools,
                fallback_error,
            ) = await _start_with_required_fallback(
                attachment, session_id, started_in, initial_tools
            )
        except BaseException:
            session.provider = None
            raise
        session.note_core_mcps(started_in.mcps.keys())
        probed: tuple[LocalToolDefinition, ...] | None = None
        if fallback_error is not None:
            agent_config = agent_config.model_copy(
                update={"tools": _target_tools(started_tools)}
            )
        try:
            try:
                if fallback_error is not None:
                    try:
                        probed = await _probe_refused_client_tools(
                            attachment, session_id, initial_tools, fallback_error
                        )
                    except Exception:
                        logger.warning(
                            "Target Session %s started with required tools only; "
                            "probing optional client tool groups failed",
                            session_id,
                            exc_info=True,
                        )
                    if probed is not None:
                        agent_config = agent_config.model_copy(
                            update={"tools": _target_tools(probed)}
                        )
                        if transport.declared_tools == initial_tools:
                            transport.declared_tools = probed
                if moved:
                    try:
                        # To its end, as the start's records are: a first message
                        # cancelled meanwhile must not leave the move unsent.
                        await run_to_the_end(
                            _write_move(attachment, session_id, agent_config)
                        )
                    except Exception:
                        # Refused: the Session started where it opened and stays
                        # there, its tools in that folder while Vibe shows the new one.
                        logger.warning(
                            "Target Session %s started in %s but could not move to %s",
                            session_id,
                            opened_in,
                            session.cwd,
                            exc_info=True,
                        )
                        raise
            finally:
                await self._finish_start(
                    attachment, session, context, agent_config, derived
                )
                await _run_start_steps(
                    session_id,
                    {
                        "write the tools declared while it started": lambda: (
                            _write_tools_during_start(
                                attachment,
                                transport,
                                session_id,
                                probed if probed is not None else initial_tools,
                            )
                        )
                    },
                )
        finally:
            # The target holds the Session from here, even when this is
            # cancelled: the next command must not start it again.
            transport.mark_started(started.last_event_id)
        return started.last_event_id

    async def _finish_start(
        self,
        attachment: LocalManagerAttachment,
        session: TargetRuntimeSession,
        context: UnifiedSessionContext,
        agent: AgentConfig,
        derived: SessionConfig,
    ) -> None:
        """Record what ``session`` started on and write a pick made meanwhile.

        The target holds the Session from here: each step's failure is
        logged, not raised, so the next command does not start it again, and
        does not keep the other steps from running. The records are saved even
        when the start is cancelled: the Session is never started again, so a
        pin it takes later would otherwise stay in memory only.
        """
        session_id, provider = session.session_id, session.provider
        assert provider is not None
        records = asyncio.ensure_future(
            _run_start_steps(
                session_id,
                {
                    "save its provider": lambda: asyncio.to_thread(
                        self._save_provider, session_id, provider
                    ),
                    "save its pins": lambda: session.save_pins(derived),
                    "save its plugin lock": lambda: self._save_plugin_lock(
                        session_id, session
                    ),
                    "stamp its owner": lambda: self._flush_held_owner(session_id),
                },
            )
        )
        self._start_records[session_id] = records
        records.add_done_callback(lambda _: self._start_records.pop(session_id, None))
        await asyncio.shield(records)
        await _run_start_steps(
            session_id,
            {
                "write a model picked while it started": lambda: (
                    _write_picks_during_start(
                        attachment, session, context, agent, derived, provider
                    )
                ),
                "send a title given before it started": lambda: self._send_held_title(
                    session_id
                ),
                "send an archive given before it started": lambda: (
                    self._send_held_archive(session_id)
                ),
            },
        )

    async def _bound_open_context(
        self,
        session_id: str,
        context: UnifiedSessionContext,
        plugin_binder: SessionPluginBinder | None,
        plugin_provider: UnifiedPluginProvider | None,
    ) -> UnifiedSessionContext:
        if plugin_binder is None:
            return context
        bound_plugin_mcp = next(
            (
                rec.plugin_session.session.context.plugin_mcp
                for rec in reversed(self._open_stack.get(session_id, ()))
                if rec.plugin_session is not None
                and rec.plugin_session.session.context is not None
            ),
            context.plugin_mcp,
        )
        bound_catalog = context.mcp_catalog
        if context.config_orchestrator.config.enable_mcp:
            from vibe.app_server._runtime import merge_plugin_mcp_into_catalog
            from vibe.app_server._unified_harness_backend_adapter import (
                _configured_mcp_catalog,  # pyright: ignore[reportPrivateUsage]
            )

            bound_catalog = merge_plugin_mcp_into_catalog(
                await _configured_mcp_catalog(context),
                bound_plugin_mcp,
                authentication=context.mcp_authentication,
                principal_scope=context.mcp_principal_scope,
            )
        return replace(
            context,
            mcp_catalog=bound_catalog,
            plugin_mcp=bound_plugin_mcp,
            plugin_provider=plugin_provider or context.plugin_provider,
        )

    async def _bind_session_plugins(
        self, session_id: str, request: OpenRequest, *, create: bool
    ) -> tuple[SessionPluginBinder | None, UnifiedPluginProvider | None, PluginLockV1]:
        for record in reversed(self._open_stack.get(session_id, ())):
            if record.plugin_session is not None:
                return (
                    record.plugin_session.binder,
                    record.plugin_session.provider,
                    await record.plugin_session.session.read_plugin_lock(),
                )
        provider, store = request.context.plugin_provider, request.context.plugin_store
        if provider is None or store is None:
            return None, None, empty_plugin_binding().lock
        binder = SessionPluginBinder(provider, store)
        try:
            lock = (
                request.plugin_lock
                if create
                else await asyncio.to_thread(
                    read_target_plugin_lock, self._sessions / session_id
                )
            )
            if lock is not None:
                return (
                    binder,
                    provider,
                    (await binder.restore(lock, session_id=session_id)).lock,
                )
            requested = request.context.requested_plugins if create else ()
            return (
                binder,
                provider,
                (await binder.create(requested, session_id=session_id)).lock,
            )
        except BaseException:
            await self._release_plugin_binder_if_unused(session_id, binder)
            raise

    async def _save_plugin_lock(
        self, session_id: str, session: TargetRuntimeSession
    ) -> None:
        await write_target_plugin_lock(
            self._sessions / session_id, await session.read_plugin_lock()
        )

    @staticmethod
    def _bound_plugin_skill_names(
        session_id: str,
        session: TargetRuntimeSession,
        provider: UnifiedPluginProvider | None = None,
    ) -> set[str]:
        if (context := session.context) is None:
            return set()
        active_provider = provider if provider is not None else context.plugin_provider
        bound = (
            active_provider.bound(session_id) if active_provider is not None else None
        )
        return _plugin_skill_names(bound) | _plugin_skill_names(context.plugins)

    async def _push_reloaded_plugins(
        self,
        session_id: str,
        session: TargetRuntimeSession,
        commands: SessionApiCommands,
        *,
        plugin_provider: UnifiedPluginProvider | None = None,
        previous_plugin_skill_names: set[str] | None = None,
    ) -> None:
        if (context := session.context) is None:
            return
        active_provider = (
            plugin_provider if plugin_provider is not None else context.plugin_provider
        )
        bound = (
            active_provider.bound(session_id) if active_provider is not None else None
        ) or context.plugins
        derived, config = session.derived, context.config_orchestrator.config
        provider = next(
            (p for p in config.providers if p.name == derived.local.provider), None
        )
        strip = (previous_plugin_skill_names or set()) | _plugin_skill_names(
            context.plugins
        )

        def _build(
            current: RunningAgentHarnessState,
        ) -> tuple[
            list[MaterializedSkillDefinition], str | None, dict[str, SubagentConfig]
        ]:
            skills = [
                MaterializedSkillDefinition(
                    name=s.name, description=s.description, path=s.path
                )
                for s in current.skills
                if isinstance(s, RunningMaterializedSkill) and s.name not in strip
            ]
            seen = {s.name for s in skills}
            skills.extend(s for s in _plugin_skills(bound) if s.name not in seen)
            subagents = (
                _subagent_configs(
                    context, derived, _Root(skills=skills or None), plugins=bound
                )
                if config.enable_subagents and provider is not None
                else {}
            )
            return (
                skills,
                calculate_skill_catalog_fingerprint(skills) if skills else None,
                subagents,
            )

        await commands.write_plugins(_build)

    async def rewrite_session_plugins(
        self, session_id: str, requested: Sequence[Any]
    ) -> SessionPluginBinding:
        """Re-pin a live, idle target Session onto ``requested`` plugins."""
        async with self._session_lock(session_id):
            stack = self._open_stack.get(session_id)
            entry = stack[-1].plugin_session if stack else None
            if entry is None:
                raise HarnessSessionNotFoundError(session_id)
            binder, plugin_provider, session, commands = (
                entry.binder,
                entry.provider,
                entry.session,
                entry.commands,
            )
            if session.active_turn_id is not None:
                raise HarnessTurnConflictError(session.active_turn_id)
            if binder is None:
                if not requested:
                    return empty_plugin_binding()
                raise SessionBackendError(
                    ProtocolErrorCode.INVALID_PARAMS,
                    "The config requests plugins but no plugin provider is configured.",
                )
            previous_lock = await session.read_plugin_lock()
            previous_skills = self._bound_plugin_skill_names(
                session_id, session, plugin_provider
            )
            binding = await binder.create(requested, session_id=session_id)
            pushed, new_skills = False, set[str]()
            try:
                if session.active_turn_id is not None:
                    raise HarnessTurnConflictError(session.active_turn_id)
                session.set_plugin_lock(binding.lock)
                if not session.ephemeral:
                    new_skills = self._bound_plugin_skill_names(
                        session_id, session, plugin_provider
                    )
                    await self._push_reloaded_plugins(
                        session_id,
                        session,
                        commands,
                        plugin_provider=plugin_provider,
                        previous_plugin_skill_names=previous_skills,
                    )
                    pushed = True
                session_dir = self._sessions / session_id
                if session_dir.is_dir():
                    await write_target_plugin_lock(session_dir, binding.lock)
            except BaseException:
                session.set_plugin_lock(previous_lock)

                async def _rollback() -> None:
                    await log_failure(
                        binder.restore(previous_lock, session_id=session_id),
                        f"restore previous plugins on target Session {session_id}",
                    )
                    if pushed:
                        await log_failure(
                            self._push_reloaded_plugins(
                                session_id,
                                session,
                                commands,
                                plugin_provider=plugin_provider,
                                previous_plugin_skill_names=new_skills,
                            ),
                            f"roll back reloaded plugins on target Session {session_id}",
                        )

                await run_to_the_end(_rollback(), reraise_cancelled=False)
                raise
            return binding

    async def delete(
        self, session_id: str, *, owner: object | None = None
    ) -> list[str]:
        """Delete the Session and its subagents, then its folder.

        A Session the target never started has only the app server's files.
        """
        async with self._session_lock(session_id):
            self._require_unowned(session_id, owner)
            if (records := self._start_records.get(session_id)) is not None:
                await asyncio.wait({records})
            if (self._sessions / session_id / TARGET_JOURNAL).is_file():
                attachment = LocalSessionTransport.attach(self._manager)
                try:
                    with session_refusals(session_id):
                        deleted = await attachment.request(
                            "app_server/catalog/delete",
                            target_procedures.CatalogDeleteParams(
                                session_id=session_id
                            ),
                            target_procedures.CatalogDeleteResponse,
                        )
                finally:
                    await attachment.close()
                tree = deleted.tree_session_ids
            else:
                tree = [session_id]
            for deleted_id in tree:
                self._cancel_deferred_unload(deleted_id)
                self._recovery.forget(deleted_id)
                self._forget(deleted_id)
                await self._release_lease_if_closed(deleted_id)
                self._drop_bound_state(deleted_id, force=True)
                self._snapshot_summaries.pop(deleted_id, None)
                evict_target_pins_cache(self._sessions / deleted_id)
                await asyncio.to_thread(
                    shutil.rmtree,
                    self._sessions / deleted_id,
                    onexc=_log_removal_failure,
                )
            return tree

    # Each held value is dropped once sent: one that fails stays until the
    # Session closes, and does not keep the other from being sent.
    async def _send_held_title(self, session_id: str) -> None:
        if (title := self._titles_before_start.get(session_id)) is not None:
            await self._send_title(session_id, title, None)
            self._titles_before_start.pop(session_id, None)

    async def _send_held_archive(self, session_id: str) -> None:
        if (archived := self._archives_before_start.get(session_id)) is not None:
            await self._send_archive(session_id, archived, None)
            self._archives_before_start.pop(session_id, None)

    async def write_title(
        self, session_id: str, title: str, *, closed: ClosedBinding | None = None
    ) -> None:
        # A rename of a Session this store does not hold locks it to write its
        # catalog, so it holds the maintenance lease, before the store lock as a
        # closed archive takes it before its own: an open elsewhere waits for it
        # rather than being refused as busy. One that opens meanwhile only makes
        # the hold needless; one that leaves this store meanwhile is renamed
        # again with the lease.
        def held_here() -> bool:
            return session_id in self._open or (
                session_id in self._manager.listed_session_ids()
            )

        while True:
            skips_maintenance = closed is None or held_here()
            async with (
                nullcontext()
                if skips_maintenance
                else _maintenance_pass(self._sessions.parent),
                self._session_lock(session_id),
            ):
                if skips_maintenance and closed is not None and not held_here():
                    continue
                if not (self._sessions / session_id / TARGET_JOURNAL).is_file():
                    self._titles_before_start[session_id] = title.strip()
                    return
                self._titles_before_start.pop(session_id, None)
                try:
                    await self._send_title(session_id, title, closed)
                finally:
                    await self._unload_if_closed(session_id, "title write")
                return

    async def _send_title(
        self, session_id: str, title: str, closed: ClosedBinding | None
    ) -> None:
        params = target_procedures.CatalogRenameParams(
            session_id=session_id, title=title.strip()
        )
        if closed is None or session_id in self._manager.listed_session_ids():
            await _catalog_request(
                self._manager,
                "app_server/catalog/rename",
                params,
                target_procedures.CatalogRenameResponse,
                session_id,
            )
            return
        await closed()
        # Vibe's lease of the Session, held while its catalog is written, as the
        # local runtime's rename of a closed Session holds it: an open elsewhere
        # waits for it rather than finding the Session's lock held. One another
        # process has open is refused as busy.
        held = SessionLease(self._sessions.parent, session_id)
        try:
            await _acquire_lease(held)
        except SessionLeaseBusy as busy:
            _raise_busy(busy)
        try:
            await self._update_closed_catalog(
                session_id, "app_server/catalog/rename", params
            )
        finally:
            await asyncio.to_thread(held.release)

    async def archive(
        self, session_id: str, archived: bool, *, closed: ClosedBinding | None = None
    ) -> None:
        async with self._session_lock(session_id):
            if not (self._sessions / session_id / TARGET_JOURNAL).is_file():
                self._archives_before_start[session_id] = archived
                return
            self._archives_before_start.pop(session_id, None)
            try:
                await self._send_archive(session_id, archived, closed)
            finally:
                await self._unload_if_closed(session_id, "archive")

    async def _send_archive(
        self, session_id: str, archived: bool, closed: ClosedBinding | None
    ) -> None:
        params = target_procedures.CatalogArchiveParams(
            session_id=session_id, archived=archived
        )
        if closed is None or session_id in self._manager.listed_session_ids():
            await _catalog_request(
                self._manager,
                "app_server/catalog/archive",
                params,
                target_procedures.CatalogArchiveResponse,
                session_id,
            )
            return
        await closed()
        await self._update_closed_catalog(
            session_id, "app_server/catalog/archive", params
        )

    async def _verify_closed_source_has_no_active_client_hooks(
        self, source_id: str
    ) -> None:
        """Refuse forking a closed source that has unfinished work and saved client hooks."""
        if source_id in self._manager._sessions.records:
            active_members = [
                member
                for member in self._manager._sessions.tree(source_id)
                if (
                    member.state is not None and member.state.active_turn_id is not None
                )
                or _resident_member_has_pending_non_turn_work(
                    self._manager._sessions, member
                )
            ]
            for member in active_members:
                hooks = (
                    member.agent_config.hooks if member.agent_config is not None else ()
                )
                if installed := _installed_client_hook_definitions(hooks):
                    raise _client_hook_resume_conflict((), installed)
            return
        await self._recovery.saved_left_turns(source_id)
        if not self._recovery.has_saved_client_hooks(
            source_id
        ) and not self._recovery.saved_children_need_hook_check(source_id):
            return
        journal = self._sessions / source_id / TARGET_JOURNAL
        files = _open_session_files(journal)
        with _saved_hook_journal_refusals(source_id, is_subagent=False):
            snapshot = await files.lock(source_id)
            try:
                conflict = await self._find_saved_tree_hook_conflict(
                    source_id, journal, snapshot, ()
                )
            finally:
                files.unlock()
        if conflict is not None:
            _, conflict_installed = conflict
            raise _client_hook_resume_conflict((), conflict_installed)

    async def _verify_resume_client_hooks_before_reopen(
        self,
        session_id: str,
        context: UnifiedSessionContext,
        *,
        interrupt_left: bool,
        saved_left: Sequence[tuple[str, str]],
        verified_children: set[str] | None = None,
        pins: TargetSessionPins | None = None,
    ) -> None:
        """Refuse reopening an active saved tree or mismatched subagent tree before workers start."""
        if (
            not interrupt_left
            and any(member_id == session_id for member_id, _ in saved_left)
            and (
                _context_has_hooks(context)
                or self._recovery.has_saved_client_hooks(session_id)
            )
        ):
            await self._load_and_verify_saved_running_turn_agent(session_id, pins)
        requested = _requested_client_hook_definitions(context)
        if (record := self._manager._sessions.records.get(session_id)) is not None:
            tree = list(self._manager._sessions.tree(session_id))
            await _verify_resident_and_saved_children_before_reopen(
                self._manager,
                getattr(self, "_sessions", None),
                session_id,
                record,
                tree,
                requested,
                check_saved_children=bool(
                    requested
                    or interrupt_left
                    or saved_left
                    or _record_ever_had_client_hooks(record)
                    or session_id in getattr(self, "_ever_had_client_hooks", ())
                ),
                verified_children=verified_children,
            )
            turn_members = [
                member
                for member in tree
                if member.state is not None and member.state.active_turn_id is not None
            ]
            non_turn_members = [
                member
                for member in tree
                if member not in turn_members
                and _resident_member_has_pending_non_turn_work(
                    self._manager._sessions, member
                )
            ]
            active_members = (
                non_turn_members
                if interrupt_left
                else [*turn_members, *non_turn_members]
            )
            if not active_members:
                return
            for member in (
                record,
                *(m for m in active_members if m.session_id != session_id),
            ):
                hooks = (
                    member.agent_config.hooks if member.agent_config is not None else ()
                )
                installed = _installed_client_hook_definitions(hooks)
                if installed != requested:
                    raise _client_hook_resume_conflict(requested, installed)
            return
        if self._recovery.has_unreadable_root(session_id):
            raise SessionBackendError(
                ProtocolErrorCode.CONFLICT,
                f"Session '{session_id}' has an unreadable saved journal.",
            )
        if (
            unreadable := self._recovery.unreadable_running_child(session_id)
        ) is not None:
            _raise_for_unreadable_running_child(unreadable)
        if not requested and not self._recovery.has_saved_client_hooks(session_id):
            needs_child_check = self._recovery.saved_children_need_hook_check(
                session_id
            )
            interrupt_children = bool(
                interrupt_left
                and saved_left
                and self._recovery.has_saved_children(session_id)
            )
            if not needs_child_check and not interrupt_children:
                return
            child_ids = self._recovery.saved_child_ids(session_id)
            if child_ids:
                await _verify_saved_children_without_root_lock(
                    self._sessions,
                    child_ids,
                    requested,
                    verified_children=verified_children,
                )
                return
        journal = self._sessions / session_id / TARGET_JOURNAL
        files = _open_session_files(journal)
        conflict: tuple[Literal["subagent", "active"], list[Any]] | None = None
        with _saved_hook_journal_refusals(session_id, is_subagent=False):
            snapshot = await files.lock(session_id)
            try:
                conflict = await self._find_saved_tree_hook_conflict(
                    session_id,
                    journal,
                    snapshot,
                    requested,
                    interrupt_left=interrupt_left,
                    saved_left=saved_left,
                    check_all_children=True,
                    verified_children=verified_children,
                )
            finally:
                files.unlock()
        if conflict is not None:
            kind, installed = conflict
            if kind == "subagent":
                raise _subagent_client_hook_resume_conflict(requested, installed)
            raise _client_hook_resume_conflict(requested, installed)

    async def _find_saved_tree_hook_conflict(
        self,
        session_id: str,
        journal: Path,
        snapshot: Any,
        requested: Sequence[Any],
        *,
        interrupt_left: bool = False,
        saved_left: Sequence[tuple[str, str]] = (),
        check_all_children: bool = False,
        verified_children: set[str] | None = None,
    ) -> tuple[Literal["subagent", "active"], list[Any]] | None:
        if snapshot is None:
            return None
        left_turns = await self._recovery.saved_left_turns(session_id)
        with _saved_hook_journal_refusals(session_id, is_subagent=False):
            root_state = await load_reopen_state(journal, session_id)
        left_turn_ids = {member_id for member_id, _ in left_turns}
        pending: list[tuple[str, RuntimeSessionState | None]] = [
            (session_id, root_state)
        ]
        seen = {session_id}
        any_active_work = bool(left_turns)
        saved_children: list[tuple[str, RuntimeSessionState | None]] = []
        active_children: list[tuple[str, RuntimeSessionState]] = []
        while pending:
            member_id, state = pending.pop(0)
            if state is None:
                with _saved_hook_journal_refusals(
                    member_id, is_subagent=member_id != session_id
                ):
                    state = await load_reopen_state(
                        self._sessions / member_id / TARGET_JOURNAL, member_id
                    )
            if member_id != session_id:
                saved_children.append((member_id, state))
            if state is None:
                continue
            member_active = member_id in left_turn_ids or _saved_state_has_active_work(
                state
            )
            if member_active:
                any_active_work = True
                if member_id != session_id:
                    active_children.append((member_id, state))
            for child in state.children.values():
                if not isinstance(child, RunningChild | IdleChild | FailedChild):
                    continue
                child_id = str(child.session_id)
                if child_id not in seen:
                    seen.add(child_id)
                    pending.append((child_id, None))
        if (
            check_all_children
            and (
                conflict := await _first_saved_child_hook_conflict(
                    self._sessions,
                    saved_children,
                    requested,
                    verified_children=verified_children,
                )
            )
            is not None
        ):
            return ("subagent", conflict)
        # On a cold session, interruptLeftTurn only cancels saved left turns — it
        # does not cancel queued pending inputs or other non-turn pending work.
        if (interrupt_left and saved_left) or not any_active_work:
            return None
        if (
            conflict := _saved_member_hook_conflict(snapshot, root_state, requested)
        ) is not None:
            return ("active", conflict)
        if (
            not check_all_children
            and (
                conflict := await _first_saved_child_hook_conflict(
                    self._sessions, active_children, requested
                )
            )
            is not None
        ):
            return ("active", conflict)
        return None

    def _tree_has_client_hooks(self, session_id: str) -> bool:
        return any(
            member.agent_config is not None
            and bool(_installed_client_hook_definitions(member.agent_config.hooks))
            for member in self._manager._sessions.tree(session_id)
        )

    def _verify_resident_subagent_client_hooks(
        self, subagent_turns: Sequence[tuple[str, str]], context: UnifiedSessionContext
    ) -> None:
        requested = _requested_client_hook_definitions(context)
        for child_id, _ in subagent_turns:
            child = self._manager._sessions.records.get(child_id)
            if child is None:
                continue
            hooks = child.agent_config.hooks if child.agent_config is not None else ()
            installed = _installed_client_hook_definitions(hooks)
            if installed != requested:
                raise _client_hook_resume_conflict(requested, installed)

    async def _sync_or_verify_resume_config_after_reopen(
        self,
        attachment: LocalManagerAttachment,
        session_id: str,
        context: UnifiedSessionContext,
        derived: SessionConfig,
        *,
        turn_limit: int | None,
        plugins: Any | None = None,
        left_turn: str | None,
        ended_left_turn: bool,
        verified_children: set[str] | None = None,
        before_config_write: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        if ended_left_turn or left_turn is None:
            if not ended_left_turn and (
                _requested_client_hook_definitions(context)
                or self._tree_has_client_hooks(session_id)
            ):
                subagent_turns, _ = self._learn_left_subagent_turns(
                    session_id, ended_since=now_ms()
                )
                if subagent_turns:
                    await _ensure_target_resume_client_hooks(
                        attachment, session_id, context
                    )
                    self._verify_resident_subagent_client_hooks(subagent_turns, context)
            await self._verify_existing_subagent_client_hooks(
                attachment, session_id, context, verified_children=verified_children
            )
            if before_config_write is not None:
                await before_config_write()
            await _sync_context_limits(
                attachment,
                session_id,
                context,
                derived,
                turn_limit=turn_limit,
                plugins=plugins,
            )
            if _requested_client_hook_definitions(
                context
            ) or self._tree_has_client_hooks(session_id):
                self._ever_had_client_hooks.add(session_id)
            return
        await _ensure_target_resume_client_hooks(attachment, session_id, context)
        if _requested_client_hook_definitions(context) or self._tree_has_client_hooks(
            session_id
        ):
            self._ever_had_client_hooks.add(session_id)
            subagent_turns, _ = self._learn_left_subagent_turns(
                session_id, ended_since=now_ms()
            )
            if subagent_turns:
                self._verify_resident_subagent_client_hooks(subagent_turns, context)
        await self._verify_existing_subagent_client_hooks(
            attachment, session_id, context, verified_children=verified_children
        )

    async def _verify_existing_subagent_client_hooks(
        self,
        attachment: LocalManagerAttachment,
        session_id: str,
        context: UnifiedSessionContext,
        *,
        verified_children: set[str] | None = None,
    ) -> None:
        """Refuse rebinding a root before mutating it when an existing subagent's
        persisted client:* hooks differ from the requested ordered bindings.

        The Harness refuses ``app_server/session/config/write`` on subagent
        sessions, so existing child hooks cannot be rewritten on resume.
        Resident children are checked from in-memory records; unloaded children
        are checked via bounded saved-file reads when client hooks are active,
        requested, or were ever attached to this session, never reopening idle
        children via ``config/read``.
        """
        root_record = self._manager._sessions.records.get(session_id)
        if root_record is None or not getattr(root_record, "has_children", False):
            return
        requested = _requested_client_hook_definitions(context)
        sessions_dir = getattr(self, "_sessions", None)
        ever_had = getattr(self, "_ever_had_client_hooks", None)
        check_unloaded = bool(
            requested
            or _record_ever_had_client_hooks(root_record)
            or (ever_had is not None and session_id in ever_had)
            or self._recovery.has_saved_client_hooks(session_id)
            or self._recovery.saved_children_need_hook_check(session_id)
        )
        unloaded = getattr(self._manager._sessions, "unloaded_children", ())
        pending = [session_id]
        seen = {session_id}
        while pending:
            parent_id = pending.pop(0)
            for item in await _list_subagents_via_session_api(attachment, parent_id):
                child_id = item.session.id
                if child_id in seen:
                    continue
                seen.add(child_id)
                pending.append(child_id)
                child_record = self._manager._sessions.records.get(child_id)
                if child_record is not None:
                    installed = _record_client_hook_definitions(child_record)
                    if installed != list(requested):
                        raise _subagent_client_hook_resume_conflict(
                            requested, installed
                        )
                    continue
                if sessions_dir is not None and child_id in unloaded:
                    if not check_unloaded or (
                        verified_children is not None and child_id in verified_children
                    ):
                        continue
                    if (
                        conflict := await _read_saved_child_conflict(
                            sessions_dir, child_id, requested
                        )
                    ) is not None:
                        raise _subagent_client_hook_resume_conflict(requested, conflict)
                    continue
                await _verify_child_client_hooks(attachment, child_id, requested)

    async def _update_closed_catalog(
        self,
        session_id: str,
        method: str,
        params: target_procedures.CatalogRenameParams
        | target_procedures.CatalogArchiveParams,
    ) -> None:
        """Update saved catalog metadata under the file lock without reopening
        the Runtime, so an unfinished Turn stays untouched.
        """
        journal = self._sessions / session_id / TARGET_JOURNAL
        files = LocalSessionFiles(journal)
        with session_refusals(session_id):
            snapshot = await files.lock(session_id)
            try:
                if snapshot is None:
                    raise SessionControlPlaneError(
                        SESSION_UNREADABLE,
                        f"Local Session {session_id!r} has no saved read model",
                    )
                record = LocalSessionRecord.from_snapshot(snapshot)
                record.validate_public_procedure(method)
                record.has_children = await asyncio.to_thread(
                    self._saved_has_children, journal, session_id
                )
                record.files = files
                await record.request(method, params)
            finally:
                files.unlock()

    @staticmethod
    def _saved_has_children(journal: Path, session_id: str) -> bool:
        """Preserve the summary's children hint so catalog writes do not hide subagents."""
        stat = saved_snapshot_stat(journal)
        if stat is None:
            return True
        summary = load_fresh_summary(journal, session_id, stat)
        if summary is None or summary.has_children is None:
            return True
        return summary.has_children

    async def _unload_if_closed(self, session_id: str, after: str) -> None:
        """Release a Session no open holds from the shared manager, as a close
        does, so its lock does not wait for the manager's idle timeout.
        """
        if session_id in self._open:
            return
        try:
            if not await self._unload_session(session_id):
                self._schedule_deferred_unload(session_id)
        except asyncio.CancelledError:
            self._schedule_deferred_unload(session_id)
            raise
        except Exception:
            logger.warning(
                "Failed to unload closed target Session %s after %s",
                session_id,
                after,
                exc_info=True,
            )
            self._schedule_deferred_unload(session_id)

    async def read_preview(
        self, session_id: str, cwd: str, history_limit: int
    ) -> SessionSnapshot:
        """A Session no open here holds, read from its saved state: the read
        takes no lock, so another process can resume it meanwhile.

        It does not load the folder's config, instructions or git state,
        which only a model call would use.
        """
        if not (self._sessions / session_id / TARGET_JOURNAL).is_file():
            raise SessionBackendError(
                ProtocolErrorCode.NOT_FOUND, f"Session not found: {session_id}"
            )

        async def folder_only() -> tuple[str, None]:
            return cwd, None

        async with self._catalog_manager(session_id, folder_only) as manager:
            attachment = LocalSessionTransport.attach(manager)
            try:
                transport = TargetSessionApiTransport(
                    attachment, session_id, start=None
                )
                with session_refusals(session_id):
                    return await read_snapshot(
                        transport, session_id, Path(cwd), history_limit
                    )
            finally:
                await attachment.close()

    @asynccontextmanager
    async def _catalog_manager(
        self, session_id: str, closed: ClosedBinding | None
    ) -> AsyncIterator[LocalSessionManager]:
        """The shared manager when it holds the Session; else a short-lived one.

        The shared manager would keep a Session it loaded, and its lock, until its
        idle wait ends (about two minutes). The short-lived one binds the Session as
        a resume would, or only its folder for a read; closing it unloads the Session as an app server exit does,
        so another process can resume it at once. What it bound goes with it.
        """
        if closed is None or session_id in self._manager.listed_session_ids():
            yield self._manager
            return
        cwd, context = await closed()
        # Shared by the Session's closed calls in progress: the last to end drops
        # it. An open of the Session that is still binding keeps what it set.
        calls = self._closed_calls.setdefault(session_id, _ClosedCalls(Path(cwd)))
        calls.count += 1
        try:
            if context is not None and session_id not in self._runtime:
                provider = await asyncio.to_thread(self._started_provider, session_id)
                credentials = self._build_credentials(context, provider)
                # An open may have set its own while the provider was read.
                if credentials is not None and session_id not in self._runtime:
                    calls.runtime = self._runtime[session_id] = _RuntimeState(
                        credentials=credentials
                    )
            manager = self._new_manager(shared=False)
            try:
                yield manager
            finally:
                await manager.close()
        finally:
            calls.count -= 1
            if calls.count == 0:
                del self._closed_calls[session_id]
                # Only what these calls set: an open of the Session sets its own.
                if (runtime := calls.runtime) is not None and (
                    self._runtime.get(session_id) is runtime
                ):
                    del self._runtime[session_id]
                if session_id not in self._open and (
                    session_id not in self._manager.listed_session_ids()
                ):
                    self._bound.pop(session_id, None)

    def _new_manager(self, *, shared: bool = True) -> LocalSessionManager:
        sessions = self._sessions
        manager_kwargs: dict[str, Any] = (
            {"http_transport_pool": self._http_transport_pool}
            if self._http_transport_pool is not None
            else {}
        )
        return LocalSessionManager(
            contextual_binding_factory=(
                self._bind if shared else partial(self._bind, shared=False)
            ),
            journal_factory=lambda session_id: JsonFileSessionJournal(
                sessions / session_id / TARGET_JOURNAL
            ),
            saved_sessions=SavedSessionsPolicy(
                session_ids=lambda: _saved_session_ids(sessions)
            ),
            callback_timeout=_APPROVAL_DEADLINE,
            # `_bind` runs a Session's tools in its `workdir`: a `config/write`
            # that changes it moves the Session.
            binds_workdir=True,
            sink=fan_out(self._observations, self._genai_spans, self._recovery),
            completion_observation_contexts=self._observations.context,
            genai_trace_parents=self._genai_spans.trace_parent,
            # Data groups a Session with its forks by its ID's last 12
            # characters, as on the local runtime.
            fork_session_id_factory=generate_fork_session_id,
            **manager_residency_kwargs(),
            **manager_kwargs,
        )

    def active_turn_id(self, session_id: str) -> str | None:
        """The Turn an open of the Session in this process runs, if any."""
        for record in self._open_stack.get(session_id, ()):
            if record.transport is not None and record.transport.active_turn_id:
                return record.transport.active_turn_id
        return None

    async def catalog(self) -> list[CatalogSession]:
        page = await _catalog_request(
            self._manager,
            "app_server/catalog/list",
            target_procedures.CatalogListParams(
                include_archived=True, page=ListPageRequest(limit=_CATALOG_PAGE)
            ),
            target_procedures.CatalogListResponse,
        )
        return list(page.items)

    async def close_session(self, session: RuntimeSessionPort) -> None:
        session_id = session.session_id

        async def _close() -> None:
            async with self._session_lock(session_id):
                try:
                    await session.shutdown()
                finally:
                    try:
                        if session_id not in self._open:
                            if (
                                records := self._start_records.get(session_id)
                            ) is not None:
                                await asyncio.wait({records})
                            if not await self._unload_session(session_id):
                                self._schedule_deferred_unload(session_id)
                    finally:
                        # After the unload, so another process that takes the
                        # lease finds the runtime's lock free too. A follower
                        # that keeps the Session loaded keeps the lease with
                        # the runtime's lock, until the deferred unload.
                        await self._release_lease_if_closed(session_id)

        task = asyncio.create_task(_close())
        cancelled = False
        try:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    cancelled = True
        finally:
            if not task.done():
                task.cancel()
                with suppress(BaseException):
                    await task
        if cancelled:
            raise asyncio.CancelledError

    def _cancel_deferred_unload(self, session_id: str) -> None:
        task = self._deferred_unloads.pop(session_id, None)
        if task is not None and not task.done():
            task.cancel()

    def _schedule_deferred_unload(self, session_id: str) -> None:
        if self._manager._close_task is not None:
            return
        existing = self._deferred_unloads.get(session_id)
        if existing is not None and not existing.done():
            return
        logger.debug(
            "Deferring target Session %s unload until residency is unwatched",
            session_id,
        )
        task = asyncio.create_task(
            self._unload_when_unwatched(session_id),
            name=f"target-session-unload:{session_id}",
        )
        self._deferred_unloads[session_id] = task

        def _cleanup(done: asyncio.Task[None]) -> None:
            if self._deferred_unloads.get(session_id) is done:
                self._deferred_unloads.pop(session_id, None)
            if not done.cancelled() and (exc := done.exception()) is not None:
                logger.warning(
                    "Deferred unload of target Session %s failed",
                    session_id,
                    exc_info=exc,
                )

        task.add_done_callback(_cleanup)

    async def _unload_when_unwatched(self, session_id: str) -> None:
        """Unload a closed Session once nothing keeps it loaded, then release
        Vibe's lease unless an open took the Session back meanwhile.

        When the manager ends, deletes or closes the Session instead, the wait
        stops without an unload and the lease goes at once, possibly just
        before the Session leaves memory. A cancelled unload leaves the lease
        to its canceller: an open keeps it, and a delete or the store's close
        releases it.
        """
        cancelled = False
        try:
            await self._wait_and_unload(session_id)
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            if not cancelled and session_id in self._leases:
                async with self._session_lock(session_id):
                    await self._release_lease_if_closed(session_id)

    async def _wait_and_unload(self, session_id: str) -> None:
        manager = self._manager
        while manager._close_task is None:
            if (
                session_id in self._open
                or session_id in manager._cancels
                or session_id in manager._deletes
            ):
                return
            if session_id not in manager._sessions.records:
                async with self._session_lock(session_id):
                    if session_id in self._open:
                        return
                    if await self._unload_session(session_id):
                        await self._release_lease_if_closed(session_id)
                        return
                continue
            residencies = [
                manager._sessions.residency(record.session_id)
                for record in manager._sessions.tree(session_id)
            ]
            waiting_follower = next((r for r in residencies if r.followers), None)
            if waiting_follower is not None:
                await waiting_follower.unfollowed.wait()
                continue
            waiting_user = next((r for r in residencies if r.users), None)
            if waiting_user is not None:
                await waiting_user.released.wait()
                continue
            async with self._session_lock(session_id):
                if session_id in self._open:
                    return
                if await self._unload_session(session_id):
                    # In the same hold as the unload: another process that sees
                    # the lease free finds the runtime's lock free too.
                    await self._release_lease_if_closed(session_id)
                    return

    async def _unload_session(self, session_id: str) -> bool:
        """Unload ``session_id``'s tree from the manager without ending it on disk.

        Returns ``True`` when the session is no longer resident (already absent
        or unloaded) and ``False`` when active ownership, followers, users, or
        a concurrent lifecycle operation keeps it resident.
        """
        manager = self._manager
        if manager._close_task is not None:
            self._drop_bound_state(session_id)
            return True
        tree_lock = manager._sessions.find_tree_lock(session_id)
        if tree_lock is None:
            self._drop_bound_state(session_id)
            await self._recovery.reset(session_id)
            return True
        async with tree_lock:
            if (
                session_id in self._open
                or manager._close_task is not None
                or session_id in manager._cancels
                or session_id in manager._deletes
            ):
                return session_id not in manager._sessions.records
            if session_id not in manager._sessions.records:
                self._drop_bound_state(session_id)
                await self._recovery.reset(session_id)
                return True
            records = list(manager._sessions.tree(session_id))
            tree = [record.session_id for record in records]
            residencies = [manager._sessions.residency(member) for member in tree]
            async with AsyncExitStack() as stack:
                for residency in residencies:
                    await stack.enter_async_context(residency.lock)
                if any(
                    residency.followers or residency.users for residency in residencies
                ):
                    return False
                for residency in residencies:
                    if residency.idle_task is not None:
                        residency.idle_task.cancel()
                        residency.idle_task = None
                errors: list[BaseException] = []
                try:
                    for residency in reversed(residencies):
                        try:
                            await manager._close_residency(residency, "unload")
                        except BaseException as error:
                            errors.append(error)
                finally:
                    manager._forget(tree)
                    manager._completion_budgets.pop(session_id, None)
                    for member in tree:
                        self._drop_bound_state(member)
                raise_if_cancelled(errors)
                if len(errors) == 1:
                    raise errors[0]
                if errors:
                    raise BaseExceptionGroup("Local Session unload failed", errors)
                await self._recovery.reset(session_id)
                self._ever_had_client_hooks.discard(session_id)
                return True

    def _drop_bound_state(self, session_id: str, *, force: bool = False) -> None:
        self._bound.pop(session_id, None)
        if force or session_id not in self._open:
            self._runtime.pop(session_id, None)

    @asynccontextmanager
    async def _using_execution(self, session_id: str) -> AsyncIterator[Any]:
        if session_id not in self._manager._sessions.records:
            raise SessionBackendError(
                ProtocolErrorCode.NOT_FOUND, f"Unknown session: {session_id}"
            )
        with session_refusals(session_id):
            try:
                async with self._manager._using_execution(session_id) as execution:
                    yield execution
            except LocalSessionClosedError as exc:
                raise SessionBackendError(
                    ProtocolErrorCode.CONFLICT, str(exc), expected=True
                ) from exc

    async def stop_background_processes(
        self, session_id: str, *, before_entry_id: str
    ) -> list[str]:
        """Stop running processes and return IDs started before ``before_entry_id``."""
        async with self._using_execution(session_id) as execution:
            runtime = execution._runtime
            if runtime is None:
                raise SessionBackendError(
                    ProtocolErrorCode.NOT_FOUND, "Session runtime is not open."
                )
            await runtime.retry_publications()
            state = execution.record._require_state()
            if not any(p.status == "running" for p in state.background_processes):
                return []
            with suppress(TimeoutError):
                await asyncio.wait_for(
                    runtime.wait_until_rewindable(ignore_running_processes=True),
                    timeout=1.0,
                )
            await execution.record.materialize_history()
            state = execution.record._require_state()
            try:
                removed_ids = plan_rewind(
                    state.history.items if state.history is not None else [],
                    state.turns.items if state.turns is not None else [],
                    before_entry_id,
                ).removed_process_ids_for(session_id)
            except RewindRefusedError as exc:
                raise_rewind_rejected(exc)
            with process_control_refusals():
                stopped = await runtime.stop_background_processes()
            if stopped is None:
                raise SessionBackendError(
                    ProtocolErrorCode.CONFLICT,
                    "The Session has work in progress.",
                    {"harnessCode": "session_busy"},
                )
            return [
                process.process_id
                for process in stopped
                if process.status == "stopped" and process.process_id not in removed_ids
            ]

    async def close(self) -> None:
        """Saved Sessions stay as their files hold them."""
        deferred = list(self._deferred_unloads.values())
        self._deferred_unloads.clear()
        for task in deferred:
            task.cancel()
        if deferred:
            await asyncio.gather(*deferred, return_exceptions=True)
        if self._start_records:
            await asyncio.wait(set(self._start_records.values()))
        try:
            await self._manager.close()
            await self._recovery.reset()
        finally:
            leases, self._leases = dict(self._leases), {}
            for session_id, lease in leases.items():
                try:
                    await asyncio.to_thread(lease.release)
                except OSError:
                    # The process exits next, which frees the lease anyway.
                    logger.warning(
                        "Could not release the lease of target Session %s",
                        session_id,
                        exc_info=True,
                    )

    def _config(self, session_id: str) -> VibeConfigSchema | None:
        state = self._open.get(session_id)
        return None if state is None else state.context().config_orchestrator.config

    @staticmethod
    def _build_credentials(
        context: UnifiedSessionContext, provider: str | None
    ) -> _TargetCredentials | None:
        # A provider gone from the config still gets its credential, which
        # answers that the provider is no longer configured.
        if context.provider_credentials is None or provider is None:
            return None
        return _target_credentials(context, provider)

    def _set_credentials(
        self,
        session_id: str,
        context: UnifiedSessionContext,
        provider: str,
        *,
        endpoint: Mapping[str, JsonValue] | None = None,
    ) -> None:
        if context.provider_credentials is None:
            return
        current = self._runtime.get(session_id)
        updated = replace(
            current or _RuntimeState(),
            credentials=_target_credentials(context, provider),
            context=current.context if current and current.context else lambda: context,
            endpoint=endpoint,
        )
        self._runtime[session_id] = updated
        if stack := self._open_stack.get(session_id):
            stack[-1].runtime = updated

    def _seed_endpoint(
        self, owner: str, state: _RuntimeState, endpoint: Mapping[str, JsonValue]
    ) -> _RuntimeState:
        updated = replace(state, endpoint=endpoint)
        self._runtime[owner] = updated
        if stack := self._open_stack.get(owner):
            stack[-1].runtime = updated
        if (
            closed := self._closed_calls.get(owner)
        ) is not None and closed.runtime is state:
            closed.runtime = updated
        return updated

    async def _relist_mcps(self, session_id: str, source_ids: AbstractSet[str]) -> bool:
        remaining = frozenset(source_ids)
        superseded = 0
        while remaining:
            worker = self._manager._sessions.worker(session_id)
            if (
                worker is None
                or worker._host is None
                or worker._runtime is None
                or _worker_is_closed(worker)
            ):
                break
            try:
                host = worker._require_host()
                runtime = worker._require_runtime(session_id)
            except (LocalSessionClosedError, LocalSessionProcedureError):
                break
            if _runtime_is_closed(runtime):
                break
            try:
                result = await host.relist_capability_sources(runtime, remaining)
            except CapabilitySourceNotFoundError as exc:
                next_remaining = remaining - exc.source_ids
                if not next_remaining or next_remaining == remaining:
                    break
                remaining = next_remaining
                continue
            except LocalSessionClosedError:
                break
            except RuntimeError:
                if (
                    _runtime_is_closed(runtime)
                    or _worker_is_closed(worker)
                    or self._manager._sessions.worker(session_id) is not worker
                ):
                    break
                raise
            if getattr(result, "outcome", None) != "superseded":
                break
            superseded += 1
            if superseded > _MAX_RELIST_SUPERSEDED_RETRIES:
                return False
        return True

    async def _move_provider(
        self, session: TargetRuntimeSession, provider: str
    ) -> None:
        """Run ``session`` on ``provider``'s credential, which the target now
        calls, and save it as the provider a reopen binds.

        The credential switches before this first awaits, so no model call
        made after the write that moved the Session uses the old one.
        """
        session_id = session.session_id
        context = session.context
        self._set_credentials(
            session_id,
            context,
            provider,
            endpoint=_written_endpoint(context, provider) or {},
        )
        try:
            await asyncio.to_thread(self._save_provider, session_id, provider)
        except OSError:
            logger.warning(
                "Target Session %s moved to provider %s, but could not save it",
                session_id,
                provider,
                exc_info=True,
            )
            # A reopen must not bind the old provider's credential to the new
            # endpoint: without a record it binds none.
            with suppress(OSError):
                await asyncio.to_thread(
                    (self._sessions / session_id / _PROVIDER).unlink, missing_ok=True
                )

    def _save_provider(self, session_id: str, provider: str) -> None:
        path = self._sessions / session_id / _PROVIDER
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(provider, encoding="utf-8")

    def _started_provider(self, session_id: str) -> str | None:
        try:
            return (self._sessions / session_id / _PROVIDER).read_text(encoding="utf-8")
        except OSError:
            return None

    def _prune_released(self) -> None:
        held = {*self._manager.listed_session_ids(), *self._open}
        for released in (self._bound.keys() | self._runtime.keys()) - held:
            self._drop_bound_state(released)

    async def _admit_open_record(  # noqa: PLR0913 - one open record's collaborators
        self,
        session_id: str,
        *,
        request: OpenRequest,
        cwd: str,
        turn_limit: int | None,
        credentials: _TargetCredentials | None,
        observations: TargetObservationQueue,
        attribution: Callable[[], Mapping[str, str]],
        derived: Callable[[], LocalRuntimeAdapterConfig],
        context: Callable[[], UnifiedSessionContext],
        prior_runtime: _RuntimeState | None,
        mcp: TargetSessionMCP | None,
        connectors: TargetSessionConnectors,
        workspace_roots: Callable[[], tuple[Path, ...]] | None = None,
        restore_mcp: Callable[[AgentConfig | None], None] | None = None,
        pins: TargetSessionPins | None = None,
        hooks_ready: bool = True,
        active_turn_id: Callable[[], str | None] = lambda: None,
        live_running_turn_agent: Callable[
            [], tuple[bool, tuple[str, str] | None] | None
        ] = lambda: None,
    ) -> LocalManagerAttachment:
        pushed = False
        try:
            existing = self._open.get(session_id)
            carried_running_turn_agent = (
                _resolved_open_running_turn_agent(existing)
                if existing is not None
                else (
                    prior_runtime.running_turn_agent
                    if prior_runtime is not None
                    else None
                )
            )
            effective_prior_runtime = prior_runtime
            if (
                not hooks_ready
                and effective_prior_runtime is not None
                and effective_prior_runtime.running_turn_agent is None
                and carried_running_turn_agent is not None
            ):
                effective_prior_runtime = replace(
                    effective_prior_runtime,
                    running_turn_agent=carried_running_turn_agent,
                )
            open_state = _OpenState(
                owner=(
                    existing.owner
                    if existing is not None
                    else (request.owner if request.owner is not None else object())
                ),
                workspace=Path(cwd),
                turn_limit=turn_limit,
                context=context,
                derived=derived,
                pins=pins,
                active_turn_id=active_turn_id,
                live_running_turn_agent=live_running_turn_agent,
                saved_running_turn_agent=[carried_running_turn_agent],
            )
            budget_source = request.context.completion_budget.target
            runtime_state = _RuntimeState(
                credentials=credentials,
                budget=(
                    # The models of the agent types, which a subagent's calls
                    # run on.
                    _TargetBudget(budget_source, derived, _declared_routes_of(context))
                    if budget_source is not None
                    else None
                ),
                mcp=mcp,
                connectors=connectors,
                derived=derived,
                context=context,
                workspace_roots=workspace_roots,
                endpoint=None if prior_runtime is None else prior_runtime.endpoint,
            )
            record = _OpenRecord(
                observations=observations,
                open=open_state,
                runtime=runtime_state,
                restore_mcp=restore_mcp,
                hooks_ready=hooks_ready,
                prior_runtime=None if hooks_ready else effective_prior_runtime,
            )
            self._observations.follow(session_id, observations, attribution)
            self._open_stack.setdefault(session_id, []).append(record)
            self._open[session_id] = open_state
            if hooks_ready or effective_prior_runtime is None:
                self._runtime[session_id] = runtime_state
            else:
                self._runtime[session_id] = effective_prior_runtime
            self._cancel_deferred_unload(session_id)
            pushed = True
            return LocalSessionTransport.attach(
                self._manager, session_id_factory=lambda: session_id
            )
        except BaseException:
            if pushed:
                self._rollback_open_record(session_id, observations, prior_runtime)
            raise

    def _live_mcp_namespaces(self, session_id: str) -> dict[str, str]:
        live_runtime = self._runtime.get(session_id)
        live_mcp = None if live_runtime is None else live_runtime.mcp
        if live_mcp is None or not live_mcp.namespaces_verified:
            return {}
        return live_mcp.assigned_namespaces()

    async def _prepare_resumed_mcp(
        self,
        session_id: str,
        *,
        observations: TargetObservationQueue,
        mcp: TargetSessionMCP,
        create: bool,
        fresh_fork: bool = False,
    ) -> tuple[
        TargetSessionPins, dict[str, str], Callable[[AgentConfig | None], None] | None
    ]:
        pins = await TargetSessionPins.load(self._sessions / session_id, create=create)
        saved_mcps: dict[str, str] = {}
        if create:
            return pins, saved_mcps, None

        def restore(
            config: AgentConfig | None, live_namespaces: Mapping[str, str] | None = None
        ) -> None:
            saved_mcps.update(_mcp_namespaces_from_config(config))
            saved_pins = (
                pins.mcp_namespaces
                if pins.mcp_namespaces_unreadable or not live_namespaces
                else {**live_namespaces, **pins.mcp_namespaces}
            )
            mcp.restore_namespaces(
                saved_pins=saved_pins,
                saved_mcps=saved_mcps,
                unreadable=pins.mcp_namespaces_unreadable,
                http_urls=_mcp_http_urls_from_config(config),
                legacy_host_servers=(
                    s.source_ref
                    for s in (getattr(config, "mcps", None) or {}).values()
                    if not fresh_fork
                    and isinstance(s, McpHostSourceConfiguration)
                    and s.source_ref
                ),
            )
            mcp.note_core_servers(saved_mcps.keys())
            self._expose_mcp(session_id, observations, mcp)

        if (live := self._manager._sessions.records.get(session_id)) is not None:
            restore(live.agent_config, self._live_mcp_namespaces(session_id))
            return pins, saved_mcps, None
        return pins, saved_mcps, restore

    def _finish_mcp_restore(self, owner: str, config: AgentConfig | None) -> None:
        if (stack := self._open_stack.get(owner)) and (
            restore := stack[-1].restore_mcp
        ) is not None:
            stack[-1].restore_mcp = None
            restore(config)

    def _expose_mcp(
        self,
        session_id: str,
        observations: TargetObservationQueue,
        mcp: TargetSessionMCP,
    ) -> None:
        stack = self._open_stack.get(session_id)
        if not stack:
            return
        for open_record in stack:
            if open_record.observations is observations:
                updated = replace(open_record.runtime, mcp=mcp)
                open_record.runtime = updated
                if open_record is stack[-1] and open_record.hooks_ready:
                    self._runtime[session_id] = updated
                return

    def _pop_open_record(
        self, session_id: str, observations: TargetObservationQueue | None
    ) -> bool:
        if observations is None:
            self._open_stack.pop(session_id, None)
            return True
        stack = self._open_stack.get(session_id)
        if not stack:
            return True
        was_top = stack[-1].observations is observations
        removed = [rec for rec in stack if rec.observations is observations]
        stack[:] = [rec for rec in stack if rec.observations is not observations]
        if not stack:
            self._open_stack.pop(session_id, None)
            return True
        if (
            removed
            and stack[0].prior_runtime is not None
            and stack[0].prior_runtime.running_turn_agent is None
            and (pinned := _resolved_open_running_turn_agent(removed[-1].open))
            is not None
        ):
            stack[0].prior_runtime = replace(
                stack[0].prior_runtime, running_turn_agent=pinned
            )
        if was_top:
            top = stack[-1]
            self._open[session_id] = top.open
            self._runtime[session_id] = (
                top.runtime
                if top.hooks_ready or top.prior_runtime is None
                else top.prior_runtime
            )
        return False

    def _rollback_open_record(
        self,
        session_id: str,
        observations: TargetObservationQueue,
        prior_runtime: _RuntimeState | None,
    ) -> None:
        self._observations.forget(session_id, observations)
        if not self._pop_open_record(session_id, observations):
            return
        self._clear_open_state(session_id)
        if session_id in self._manager._sessions.records:
            if prior_runtime is None:
                self._runtime.pop(session_id, None)
            else:
                self._runtime[session_id] = prior_runtime
            self._schedule_deferred_unload(session_id)
        else:
            self._recovery.forget(session_id)

    def _mark_open_hooks_ready(
        self,
        session_id: str,
        observations: TargetObservationQueue,
        *,
        when: bool = True,
    ) -> None:
        if not when:
            return
        stack = self._open_stack.get(session_id)
        if not stack:
            return
        for open_record in stack:
            if open_record.observations is observations:
                open_record.hooks_ready = True
                open_record.prior_runtime = None
                if open_record is stack[-1]:
                    self._runtime[session_id] = open_record.runtime
                return

    def _clear_open_state(self, session_id: str) -> None:
        # Before its config goes: a Turn still running keeps exporting with it.
        self._genai_spans.forget(session_id)
        closing = self._open.pop(session_id, None)
        if session_id not in self._manager._sessions.records:
            self._runtime.pop(session_id, None)
        elif (
            closing is not None
            and (pinned := _resolved_open_running_turn_agent(closing)) is not None
            and (rt := self._runtime.get(session_id)) is not None
        ):
            self._runtime[session_id] = replace(rt, running_turn_agent=pinned)

    async def _release_plugin_binder_if_unused(
        self, session_id: str, binder: SessionPluginBinder
    ) -> None:
        if not any(
            r.plugin_session is not None and r.plugin_session.binder is not None
            for r in self._open_stack.get(session_id, ())
        ):
            await binder.release(session_id=session_id)

    def _forget(
        self,
        session_id: str,
        observations: TargetObservationQueue | None = None,
        transport: TargetSessionApiTransport | None = None,
    ) -> None:
        """Drop what the Session's open set.

        With ``observations``, only that open ends, and the rest goes only when
        no other open of the Session is left: the same Session reopened
        meanwhile, or a reopen that failed, keeps what its open set and sends
        its own attribution.
        """
        if (
            transport is not None
            and (transports := self._transports.get(session_id)) is not None
        ):
            transports.discard(transport)
            if not transports:
                self._transports.pop(session_id, None)
        obs_empty = self._observations.forget(session_id, observations)
        stack_empty = self._pop_open_record(session_id, observations)
        if not (obs_empty and stack_empty):
            return
        self._transports.pop(session_id, None)
        self._titles_before_start.pop(session_id, None)
        self._archives_before_start.pop(session_id, None)
        self._owners_before_start.pop(session_id, None)
        self._clear_open_state(session_id)

    async def _learn_left_turn(
        self,
        attachment: LocalManagerAttachment,
        session_id: str,
        *,
        record: LocalSessionRecord | None = None,
    ) -> str | None:
        """Learn the reopened Session's latest Turn; the one it runs, if any.

        The reopen carries on a Turn a stopped process left, or ends it, with
        the outcome of a tool it abandons. Neither starts again, and a tool
        outcome names only its Turn.
        """
        if record is not None and record.state is not None:
            state = record.state
            running = state.active_turn_id
            turns = state.turns.items if state.turns is not None else []
            if turns:
                self._observations.remember_turn(session_id, turns[-1].id)
            if running is not None:
                self._observations.remember_turn(session_id, running)
            return running
        # Without pages the target answers every entry (see the transport's
        # `_paged`); only the latest Turn counts here.
        read = await attachment.request(
            "app_server/session/read",
            target_procedures.SessionReadParams(
                session_id=session_id,
                history=PageRequest(limit=1),
                turns=PageRequest(limit=1),
            ),
            target_procedures.SessionReadResponse,
        )
        running = read.state.active_turn_id
        latest = read.state.turns.items if read.state.turns is not None else []
        for turn in latest:
            self._observations.remember_turn(session_id, turn.id)
        if running is not None:
            self._observations.remember_turn(session_id, running)
        return running

    def _learn_left_subagent_turns(
        self, session_id: str, *, ended_since: int
    ) -> tuple[list[tuple[str, str]], bool]:
        """The Turn each resident subagent of the reopened Session runs, and
        whether the reopen ended one it left (see ``_ended_since``).
        """
        left: list[tuple[str, str]] = []
        ended = False
        for record in self._manager._sessions.tree(session_id):
            if record.session_id == session_id or record.state is None:
                continue
            if (running := record.state.active_turn_id) is not None:
                self._observations.remember_turn(record.session_id, running)
                left.append((record.session_id, running))
            ended = ended or _ended_since(record.state.turns, ended_since)
        return left, ended

    def _completion_metadata(self, session_id: str) -> dict[str, str]:
        """The attribution of the Session's latest open still live."""
        return self._observations.host_context_of(session_id)

    def _remember_snapshot(
        self,
        session_id: str,
        signature: FileSignature,
        snapshot: LocalSessionSnapshot | None,
        saved_message_id: str | None,
        *,
        current: bool = True,
    ) -> _SavedSnapshotSummary | None:
        if signature is None or snapshot is None:
            self._snapshot_summaries.pop(session_id, None)
            return None
        model = snapshot.agent_config.completion.get("model")
        summary = _SavedSnapshotSummary(
            signature=signature,
            running_model=model if isinstance(model, str) else None,
            saved_message_id=saved_message_id,
        )
        if not current:
            self._snapshot_summaries.pop(session_id, None)
            return summary
        if (
            len(self._snapshot_summaries) >= _SNAPSHOT_SUMMARY_MAX
            and session_id not in self._snapshot_summaries
        ):
            self._snapshot_summaries.pop(next(iter(self._snapshot_summaries)))
        self._snapshot_summaries[session_id] = summary
        return summary

    async def _snapshot_summary(self, session_id: str) -> _SavedSnapshotSummary | None:
        record_path = self._sessions / session_id / _SNAPSHOT
        signature = await asyncio.to_thread(file_signature, record_path)
        if signature is None:
            self._snapshot_summaries.pop(session_id, None)
            return None
        cached = self._snapshot_summaries.get(session_id)
        if cached is not None and cached.signature == signature:
            return cached
        _, summary = await self._load_summary(session_id, signature)
        return summary

    async def _load_summary(
        self, session_id: str, signature: FileSignature
    ) -> tuple[LocalSessionSnapshot | None, _SavedSnapshotSummary | None]:
        """Read the saved read model's tail and remember its summary.

        When the last user message is among the entries left on disk, it is looked up there
        in a worker thread. If the record changed meanwhile, the summary names no message
        and is not cached.
        """
        record_path = self._sessions / session_id / _SNAPSHOT
        snapshot, cold = await load_reopen_snapshot(
            self._sessions / session_id / TARGET_JOURNAL, session_id
        )
        message_id = (
            None if snapshot is None else _last_user_message_id(snapshot.state.history)
        )
        current = True
        if message_id is None and cold is not None:
            message_id, current = await asyncio.to_thread(
                _scan_saved_cold, cold, record_path, signature
            )
        return snapshot, self._remember_snapshot(
            session_id, signature, snapshot, message_id, current=current
        )

    async def interrupted_catalog(
        self, catalog: Sequence[CatalogSession], owner: JsonValue
    ) -> list[tuple[CatalogSession, str]]:
        return await self._recovery.interrupted_catalog(catalog, owner)

    async def _has_interrupted_turn(self, session_id: str) -> bool:
        left = await self._recovery.saved_left_turns(session_id, strict=True)
        return bool(left) and not await self.is_recovery_exhausted(left)

    async def saved_left_turns(self, session_id: str) -> list[tuple[str, str]]:
        return await self._recovery.saved_left_turns(session_id)

    async def is_recovery_exhausted(self, left: Sequence[tuple[str, str]]) -> bool:
        return await self._recovery.is_exhausted(left)

    async def saved_running_turn(self, session_id: str) -> str | None:
        """The Turn the saved Session ran when its process stopped, else one of
        its subagents', if any; read from its files, without taking the Session.
        """
        left = await self._recovery.saved_left_turns(session_id)
        return left[0][1] if left else None

    async def saved_workdir(self, session_id: str) -> str | None:
        """The folder a reopen binds the saved Session to; ``None`` without one.

        Read as a reopen reads it: the read model, with what the journal
        committed after it. A move commits its folder in the journal first.
        """
        journal = self._sessions / session_id / TARGET_JOURNAL
        with _saved_hook_journal_refusals(session_id, is_subagent=False):
            signature = await asyncio.to_thread(
                file_signature, self._sessions / session_id / _SNAPSHOT
            )
            snapshot, _ = await self._load_summary(session_id, signature)
            if snapshot is None:
                return None
            state = await self._recovery.load_journal_state(journal, session_id)
        if state is not None:
            snapshot = with_committed_config(snapshot, state, binds_workdir=True)
        return snapshot.agent_config.workdir

    def turn_limit(self, session_id: str) -> int | None:
        """The turn limit ``session_id`` is open with here, or None."""
        state = self._open.get(session_id)
        return None if state is None else state.turn_limit

    def set_turn_limit(self, session_id: str, turn_limit: int | None) -> None:
        """Update the turn limit of an open Session; None lifts it."""
        if (
            state := self._open.get(session_id)
        ) is not None and state.turn_limit != turn_limit:
            self._open[session_id] = replace(state, turn_limit=turn_limit)
        for record in self._open_stack.get(session_id, ()):
            if record.open.turn_limit != turn_limit:
                record.open = replace(record.open, turn_limit=turn_limit)

    async def running_model(self, session_id: str) -> str | None:
        """The name of the model the target saved ``session_id`` running.

        None for a Session the target never started, or whose saved state it
        cannot read: its reopen reports that.
        """
        try:
            summary = await self._snapshot_summary(session_id)
        except SessionControlPlaneError:
            logger.warning(
                "Could not read the model of target Session %s",
                session_id,
                exc_info=True,
            )
            return None
        return None if summary is None else summary.running_model

    async def _saved_message_id(self, session_id: str) -> str | None:
        """The user message the saved history names last.

        A Turn left running calls the model before this open's transport
        exists, which is what names the message of a Turn sent from here.
        """
        record = self._manager._sessions.records.get(session_id)
        if record is not None and record.state is not None:
            return await _open_last_user_message_id(record)
        try:
            summary = await self._snapshot_summary(session_id)
        except (SessionControlPlaneError, OSError):
            # Unreadable: the reopen itself refuses it.
            return None
        return None if summary is None else summary.saved_message_id

    def _live_active_model(
        self, owner: str, fallback: _OpenState | None = None
    ) -> str | None:
        live = _live_hook_state(self, owner, fallback)
        if live is None:
            return None
        context, adapter = live
        try:
            active_model = context.config_orchestrator.config.get_active_model()
            return active_model.alias or active_model.name
        except ValueError:
            return adapter.active_model_alias or adapter.active_model.model

    def _hook_active_model(
        self,
        owner: str,
        open_state: _OpenState | None,
        definition: SessionDefinition,
        *,
        is_root: bool,
    ) -> str | Callable[[], str | None] | None:
        if is_root:
            return partial(self._live_active_model, owner, open_state)
        pinned = definition.agent_config.completion.get("model")
        if isinstance(pinned, str) and pinned:
            live = _live_hook_state(self, owner, open_state)
            if live is None:
                return pinned
            return _resolve_pinned_model(live[0].config_orchestrator.config, pinned)
        return self._live_active_model(owner, open_state)

    def _subagent_name(
        self,
        session_id: str,
        binding_context: LocalSessionBindingContext | None,
        fallback: str,
    ) -> str:
        if (
            binding_context is not None
            and binding_context.lineage is not None
            and binding_context.lineage.layers
        ):
            layer_config_name = binding_context.lineage.layers[-1].config_name
            if layer_config_name:
                return layer_config_name
        record = self._manager._sessions.records.get(session_id)
        if record is not None and record.config_name:
            return record.config_name
        return fallback

    async def _ensure_resident_running_turn_agent(
        self,
        session_id: str,
        resident_turn_id: str | None,
        context: UnifiedSessionContext,
        record: LocalSessionRecord | None,
        pins: TargetSessionPins | None,
    ) -> None:
        if resident_turn_id is None:
            return
        record_has_hooks = (
            record is not None
            and record.agent_config is not None
            and bool(record.agent_config.hooks)
        )
        if not (_context_has_hooks(context) or record_has_hooks):
            return
        open_state = getattr(self, "_open", {}).get(session_id)
        current_pin = (
            None if open_state is None else open_state.current_running_turn_agent()
        )
        if current_pin is None or current_pin[0] != resident_turn_id:
            await self._load_and_verify_saved_running_turn_agent(session_id, pins)

    async def _load_and_verify_saved_running_turn_agent(
        self, session_id: str, pins: TargetSessionPins | None
    ) -> None:
        if pins is not None and pins.agent_pin_unreadable:
            raise SessionBackendError(
                ProtocolErrorCode.CONFLICT,
                "Saved agent pin is unreadable; cannot recover the unfinished turn with guaranteed hook scope.",
            )
        running_agent, meta_unreadable = await asyncio.to_thread(
            SessionDataStore(self._sessions / session_id).read_running_turn_agent
        )
        if meta_unreadable:
            raise SessionBackendError(
                ProtocolErrorCode.CONFLICT,
                "Saved running-turn agent metadata is unreadable; cannot recover the unfinished turn with guaranteed hook scope.",
            )
        if (open_state := getattr(self, "_open", {}).get(session_id)) is not None:
            open_state.saved_running_turn_agent[0] = running_agent

    def _record_root_left_turns(
        self, session_id: str, saved_left: Sequence[tuple[str, str]]
    ) -> None:
        if (open_state := self._open.get(session_id)) is None:
            return
        open_state.left_turn_ids.update(
            turn_id for member_id, turn_id in saved_left if member_id == session_id
        )

    def _live_root_agent_name(
        self, owner: str, fallback: _OpenState | None = None, turn_id: str | None = None
    ) -> str:
        state = _live_hook_source(self, owner, fallback)
        if state is None:
            return "default"
        if isinstance(state, _OpenState):
            effective_turn_id = (
                turn_id if turn_id is not None else state.active_turn_id()
            )
            if (running := state.current_running_turn_agent()) is not None:
                pinned_turn_id, pinned_agent = running
                if (
                    effective_turn_id is not None
                    and pinned_turn_id == effective_turn_id
                ):
                    return pinned_agent
            if (
                state.pins is not None
                and state.left_turn_ids
                and effective_turn_id is not None
                and effective_turn_id in state.left_turn_ids
                and (
                    saved_agent := _saved_pin_agent_name(
                        state.pins, state.context().agents
                    )
                )
            ):
                return saved_agent
        elif isinstance(state, _RuntimeState) and state.running_turn_agent is not None:
            pinned_turn_id, pinned_agent = state.running_turn_agent
            if turn_id is not None and pinned_turn_id == turn_id:
                return pinned_agent
        derived = None if state.derived is None else state.derived()
        if (applied := getattr(derived, "active_agent", None)) is not None:
            return applied
        context = None if state.context is None else state.context()
        agents = None if context is None else context.agents
        return agents.active_agent.name if agents is not None else "default"

    def _build_hook_env(
        self,
        *,
        session_id: str,
        root_id: str | None,
        workspace: Path,
        adapter: LocalRuntimeAdapterConfig,
        agent_name: str | Callable[[], str],
        turn_agent_name: Callable[[str | None], str] | None = None,
        active_model: str | Callable[[], str | None] | None,
    ) -> TargetHookEnv:
        return TargetHookEnv(
            session_id=session_id,
            cwd=workspace,
            is_main=root_id is None,
            agent_name=agent_name,
            turn_agent_name=turn_agent_name,
            session_root=self._sessions / session_id,
            parent_session_id=root_id,
            active_model=active_model,
            command_environment=adapter.command_environment,
            shell=adapter.shell,
            shell_env=adapter.env,
            base_env=adapter.base_env,
            emit_notice=persist_hook_notice,
        )

    def _root_hook_env(self, session_id: str, workspace: Path) -> TargetHookEnv | None:
        live = _live_hook_state(self, session_id)
        if live is None:
            return None
        _, adapter = live
        live_agent = partial(self._live_root_agent_name, session_id, None)
        return self._build_hook_env(
            session_id=session_id,
            root_id=None,
            workspace=workspace,
            adapter=adapter,
            agent_name=live_agent,
            turn_agent_name=live_agent,
            active_model=partial(self._live_active_model, session_id),
        )

    def _hook_registrations(
        self,
        session_id: str,
        owner: str,
        root_id: str | None,
        workspace: Path,
        open_state: _OpenState | None,
        definition: SessionDefinition,
        binding_context: LocalSessionBindingContext | None,
    ) -> _DeclaredToolCallbacks:
        if open_state is None and _live_hook_state(self, owner) is None:
            return _DECLARED_TOOLS
        parent_id = root_id if root_id is not None and root_id != session_id else None
        # Keep fallback only when owner is not tracked in _open/_runtime so a
        # resumed session never retains a strong reference to the previous client.
        fallback = (
            None
            if owner in self._open or owner in getattr(self, "_runtime", ())
            else open_state
        )

        def _resolve_hook(
            reference: CapabilityBindingReference,
        ) -> Callable[[Any], Awaitable[Any]]:
            hook_name = unquote(reference.id.removeprefix(_HOOK_BINDING_PREFIX))

            async def _dispatch(invocation: Any) -> Any:
                live = _live_hook_state(self, owner, fallback)
                outcomes = None
                if live is not None:
                    live_context, adapter = live
                    outcomes = live_context.client_hook_outcomes
                    if (
                        live_context.hooks is not None
                        and live_context.session_start_contexts is not None
                    ):
                        live_agent = partial(
                            self._live_root_agent_name, owner, fallback
                        )
                        env = self._build_hook_env(
                            session_id=session_id,
                            root_id=parent_id,
                            workspace=workspace,
                            adapter=adapter,
                            agent_name=(
                                live_agent
                                if parent_id is None
                                else self._subagent_name(
                                    session_id, binding_context, live_agent()
                                )
                            ),
                            turn_agent_name=live_agent if parent_id is None else None,
                            active_model=self._hook_active_model(
                                owner, fallback, definition, is_root=parent_id is None
                            ),
                        )
                        fn = resolve_target_hook_callable(
                            invocation,
                            hook_name,
                            hooks=live_context.hooks,
                            env=env,
                            session_start_contexts=live_context.session_start_contexts,
                            client_hooks=getattr(live_context, "client_hooks", None),
                        )
                        if fn is not None:
                            return await fn(invocation)
                if reference.id.startswith(_CLIENT_HOOK_BINDING_PREFIX):
                    return await _make_unresolved_client_hook(reference.id, outcomes)(
                        invocation
                    )
                return await _noop_hook(invocation)

            return _dispatch

        return _DeclaredToolCallbacks(hook_resolver=_resolve_hook)

    async def _bind(
        self,
        definition: SessionDefinition,
        root: LocalSessionWorkspace | None,
        binding_context: LocalSessionBindingContext | None = None,
        *,
        shared: bool = True,
    ) -> LocalSessionBinding:
        """The host resources of a Session the manager opens: a root, or one
        of its subagents.

        A subagent shares its root's: the root's open registered them. It runs
        in the root's folder, on its credential, budget, turn limit and
        attribution, and keeps its own background processes. One on another
        provider's model, as an agent type may name, calls it with that
        provider's credential, as on local Sessions.
        """
        session_id = definition.session_id
        root_id = root.definition.session_id if root is not None else None
        if session_id is not None and root_id is not None:
            self._observations.adopt(session_id, root_id)
        owner = root_id or session_id
        open_state = self._open.get(owner) if owner else None
        workspace = (
            open_state.workspace
            if open_state is not None
            else closed.workspace
            if owner and (closed := self._closed_calls.get(owner)) is not None
            else None
        )
        # Its folder, where a move puts it; one saved without it keeps the
        # folder it opened in.
        if definition.agent_config.workdir is not None:
            workspace = Path(definition.agent_config.workdir)
        if session_id is None or owner is None or workspace is None:
            raise RuntimeError(f"No folder was set for target Session {session_id!r}")
        # The Session runs under the definition its binding returns, so each bind
        # applies the last open's limit: one without lifts the limit a start saved.
        # A bind no open holds (a closed rename, archive or catalog write) keeps the
        # saved one.
        turn_limit = (
            definition.agent_config.max_iterations
            if open_state is None
            else open_state.turn_limit
        )
        definition = definition.with_agent_config(
            definition.agent_config.model_copy(update={"max_iterations": turn_limit})
        )
        command_environment_mode = _command_environment_mode(open_state, root)
        session_dir = self._sessions / session_id
        # Reported to clients, which list, follow and stop them.
        processes = BackgroundProcessToolHandler(
            TransportBackgroundProcessGateway(
                LocalBackgroundProcessTransport(
                    self._sessions / session_id / _PROCESSES,
                    default_cwd=workspace,
                    base_env=partial(self._process_base_env, owner),
                ),
                wait_slice_ms=LOCAL_PROCESS_WAIT_SLICE_MS,
            ),
            report_to_clients=True,
        )
        runtime_state = self._runtime.get(owner)
        self._bound[session_id] = _BoundConfig(
            has_credentials=runtime_state is not None
            and runtime_state.credentials is not None
        )
        registrations = self._hook_registrations(
            session_id,
            owner,
            root_id,
            workspace,
            open_state,
            definition,
            binding_context,
        )
        credentials = None
        if runtime_state is not None and runtime_state.credentials is not None:
            # A root reloaded after an idle unload has root_id == session_id: not a subagent.
            is_subagent = root is not None and root_id != session_id
            pinned_provider = (
                runtime_state.credentials.provider if is_subagent else None
            )
            if not is_subagent and runtime_state.endpoint is None:
                runtime_state = self._seed_endpoint(
                    owner, runtime_state, definition.agent_config.completion
                )
            credentials = target_credentials.PerProviderCredentials(
                for_completion=_SessionCredentials(
                    self._runtime,
                    owner,
                    pinned_provider,
                    (
                        runtime_state.endpoint
                        if runtime_state.endpoint is not None
                        else root.definition.agent_config.completion
                        if is_subagent and root is not None
                        else definition.agent_config.completion
                    ),
                ).for_completion
            )
        if shared and root_id is None:
            self._finish_mcp_restore(owner, definition.agent_config)
        return LocalSessionBinding(
            definition=definition,
            registrations=registrations,
            runtime_builtin_tools={
                **self._sandbox_tool_handlers(
                    owner, session_dir, workspace, command_environment_mode
                ),
                **build_background_process_tool_handlers(processes),
            },
            command_environment=_command_environment(command_environment_mode),
            large_output=target_large_output_policy(),
            bash=_bash_settings(open_state, root),
            filesystem=SessionSavedOutputs(session_dir),
            skill_host=_HostSkills(workspace),
            background_process_handler=processes,
            provider_credentials=_by_completion(credentials),
            completion_metadata=lambda: self._completion_metadata(owner),
            completion_budget=_SessionBudget(self._runtime, owner),
            mcp_host=_SessionMCPHost(self._runtime, owner),
            connector_host=_SessionConnectorHost(self._runtime, owner),
        )

    def _sandbox_tool_handlers(
        self,
        owner: str,
        session_dir: Path,
        workspace: Path,
        command_environment_mode: CommandEnvironmentMode,
    ) -> dict[core_protocol.RuntimeBuiltinToolName, BuiltinToolHandler]:
        extra_roots = partial(
            self._extra_roots, owner, workspace, workspace.expanduser().resolve()
        )
        bash_env = partial(self._bash_env, owner)
        executor = _HostTools(
            workspace,
            extra_roots=extra_roots,
            windows_shell=(
                None if command_environment_mode == "unix" else command_environment_mode
            ),
            bash_env=bash_env,
        )
        return {
            **build_sandbox_tool_handlers(executor),
            "file_system.read_file": SandboxToolHandler(
                "file_system.read_file",
                _HostTools(
                    workspace,
                    extra_roots=extra_roots,
                    read_roots=(saved_outputs_dir(session_dir),),
                    bash_env=bash_env,
                ),
            ),
        }

    def _extra_roots(
        self, owner: str, workspace: Path, primary: Path
    ) -> tuple[Path, ...]:
        runtime_state = self._runtime.get(owner)
        if runtime_state is None or runtime_state.workspace_roots is None:
            return ()
        return tuple(
            root
            for root in runtime_state.workspace_roots()
            if root.is_absolute() and root not in {workspace, primary}
        )

    async def _bash_env(self, owner: str) -> dict[str, str]:
        # ``_runtime`` outlives ``_open`` during resident turns after
        # ``_clear_open_state`` and drops on ``_drop_bound_state(force=True)``.
        runtime_state = self._runtime.get(owner)
        if runtime_state is None or runtime_state.derived is None:
            raise sandbox_helpers.SandboxToolError(
                "session_not_open", f"Target Session {owner} is not open"
            )
        adapter = runtime_state.derived()
        base = await asyncio.to_thread(adapter.base_env)
        return _merge_env(base, adapter.env)

    def _process_base_env(self, owner: str) -> dict[str, str]:
        runtime_state = self._runtime.get(owner)
        if runtime_state is None or runtime_state.derived is None:
            raise BackgroundProcessOperationError(
                "tool_execution_unavailable",
                f"Target Session {owner} is not open",
                retryable=False,
            )
        adapter = runtime_state.derived()
        return _merge_env(adapter.base_env(), adapter.env)


async def _turn_of_user_entry(
    attachment: LocalManagerAttachment, session_id: str, entry_id: str
) -> str:
    """The Turn the user message ``entry_id`` of ``session_id`` belongs to."""

    async def history(page: PageRequest) -> Page[HistoryEntry]:
        return (
            await attachment.request(
                "app_server/session/history/list",
                target_procedures.SessionHistoryListParams(
                    session_id=session_id, page=page
                ),
                target_procedures.SessionHistoryListResponse,
            )
        ).page

    async for entry in _all_pages(history):
        if entry.id != entry_id:
            continue
        if (
            isinstance(entry, MessageHistoryEntry)
            and entry.role == "user"
            and entry.turn_id is not None
        ):
            return entry.turn_id
        break
    raise HarnessForkEntryNotFoundError(entry_id)


async def _all_pages[ItemT](
    fetch: Callable[[PageRequest], Awaitable[Page[ItemT]]],
) -> AsyncIterator[ItemT]:
    """The items of every page ``fetch`` returns, in order."""
    cursor: str | None = None
    while True:
        page = await fetch(PageRequest(cursor=cursor, limit=_ENTRY_PAGE))
        for item in page.items:
            yield item
        cursor = page.next_cursor
        if cursor is None:
            return


def _same_folder(first: str, second: str) -> bool:
    return Path(first).resolve() == Path(second).resolve()


def _plugin_skill_names(binding: Any | None) -> set[str]:
    if binding is None:
        return set()
    return {s.name for s in binding.materialized.resolution.skills.values()}


def _plugin_skills(binding: Any | None) -> list[MaterializedSkillDefinition]:
    """The skills of ``binding``'s plugins the model is offered, as a local
    Session offers them (``_plugins._core_skills``): at their runtime path,
    which for a foreign format is the ``SKILL.md`` resolution wrote; not one
    its ``SKILL.md`` keeps from the model, nor one over the size the runtime's
    skill tool loads (``without_oversized_skills``), nor one the model refuses.
    """
    if binding is None:
        return []
    skills: list[MaterializedSkillDefinition] = []
    for skill in binding.materialized.resolution.skills.values():
        path = plugin_skill_runtime_path(skill)
        if (
            not skill.model_invocable
            or path is None
            or _skill_size(path) > MAX_SKILL_MARKDOWN_BYTES
        ):
            continue
        try:
            skills.append(
                MaterializedSkillDefinition(
                    name=skill.name, description=skill.description, path=str(path)
                )
            )
        except ValueError:
            logger.warning(
                "Dropped plugin skill %r: the target runtime refuses it",
                skill.name,
                exc_info=True,
            )
    return skills


def _skill_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        # The skill tool reports a file it cannot read when the model loads it.
        return 0


def _copy_started_records(
    source_dir: Path,
    fork_dir: Path,
    extra_mcp_namespaces: Mapping[str, str] | None = None,
) -> None:
    """Give a fork what its source's start saved: its provider, pins and plugins."""
    copy_session_record(source_dir, fork_dir, _PROVIDER)
    copy_target_pins(source_dir, fork_dir, extra_mcp_namespaces=extra_mcp_namespaces)
    copy_target_plugin_lock(source_dir, fork_dir)


def _mcp_namespaces_from_config(config: AgentConfig | None) -> dict[str, str]:
    namespaces: dict[str, str] = {}
    for key, source in (getattr(config, "mcps", None) or {}).items():
        if (
            isinstance(source, McpHostSourceConfiguration)
            and source.source_ref
            and source.namespace
        ):
            namespaces[source.source_ref] = source.namespace
        elif (
            isinstance(source, McpHttpSourceConfiguration)
            and (name := source.id or key)
            and source.namespace
        ):
            namespaces[name] = source.namespace
    return namespaces


def _mcp_http_urls_from_config(config: AgentConfig | None) -> dict[str, str]:
    return {
        name: source.url
        for key, source in (getattr(config, "mcps", None) or {}).items()
        if isinstance(source, McpHttpSourceConfiguration)
        and (name := source.id or key)
        and source.url
    }


_MAX_RELIST_SUPERSEDED_RETRIES = 2


def _runtime_is_closed(runtime: Any) -> bool:
    return bool(runtime._closing or runtime._closed or runtime._disposing)


def _worker_is_closed(worker: Any) -> bool:
    return bool(worker.closing or worker.closed or worker.record.closed)


async def _sync_resumed_mcps(
    session: TargetRuntimeSession,
    *,
    mcp: TargetSessionMCP,
    pins: TargetSessionPins,
    saved_mcps: Mapping[str, str],
    write_mcps: Callable[[Mapping[str, Any]], Awaitable[None]],
) -> None:
    session_id = session.session_id
    session.note_core_mcps(saved_mcps.keys())

    def _preserves_saved_namespaces(sources: Mapping[str, Any]) -> bool:
        dropped = saved_mcps.keys() - sources.keys()
        return dropped <= pins.persisted_mcp_namespaces.keys()

    persist_failed = False

    async def _try_persist(sources: Mapping[str, Any], label: str) -> None:
        nonlocal persist_failed
        try:
            await pins.persist_mcp_namespaces(mcp.assigned_namespaces())
        except OSError:
            if not _preserves_saved_namespaces(sources):
                raise
            persist_failed = True
            logger.warning(
                "Could not persist %sMCP namespaces for resumed target "
                "Session %s; keeping saved namespaces intact",
                label,
                session_id,
                exc_info=True,
            )

    api_sources = mcp.api_sources()
    await _try_persist(api_sources, "")
    if not mcp.namespaces_verified and not pins.mcp_namespaces_unreadable:
        mcp.restore_namespaces(
            saved_pins=pins.mcp_namespaces, saved_mcps=saved_mcps, unreadable=False
        )
        api_sources = mcp.api_sources()
        await _try_persist(api_sources, "recovered ")

    async def _write(retain: Iterable[str] = ()) -> None:
        await write_mcps(s := mcp.api_sources(retain=retain))
        session.note_core_mcps(set(s))

    if not pins.mcp_namespaces_unreadable:
        await retry_legacy_host_collision(mcp, lambda _: _write())
        if persist_failed:
            session.mark_mcp_pins_dirty()
        return
    if _preserves_saved_namespaces(mcp.api_sources(retain=saved_mcps.keys())):
        await retry_legacy_host_collision(mcp, lambda _: _write(saved_mcps.keys()))
        return
    session.mark_mcp_dirty()


async def _catalog_request[ResultT: SessionModel](
    manager: LocalSessionManager,
    method: str,
    params: SessionModel,
    result_type: type[ResultT],
    session_id: str | None = None,
) -> ResultT:
    attachment = LocalSessionTransport.attach(manager)
    try:
        with session_refusals(session_id) if session_id else nullcontext():
            return await attachment.request(method, params, result_type)
    finally:
        await attachment.close()


def _attribution(
    derived: LocalRuntimeAdapterConfig,
    *,
    sent_message_id: str | None,
    saved_message_id: str | None,
) -> dict[str, str]:
    """Vibe's attribution of a model call, as local Sessions send it.

    Read at each call, from the Session's latest settings. The message is the
    one last sent as a Turn's input, else the one the saved history names; the
    runtime sets ``call_type`` per call.
    """
    source = derived.completion_metadata
    if source is None:
        return {}
    metadata = {
        key: value for key, value in source("agent", 0).items() if key != "call_type"
    }
    named = sent_message_id
    if named is None and "message_id" not in metadata:
        named = saved_message_id
    if named is not None:
        metadata["message_id"] = named
    return metadata


async def _interrupt_left_turn(
    attachment: LocalManagerAttachment, session_id: str, turn_id: str
) -> bool:
    """End, as interrupted, the Turn a stopped process left running; whether
    it was still running.

    For a Session already open in this process: a reopen from its files ends
    the Turn itself, before its model call.
    """
    with session_refusals(session_id):
        # A Turn that ended meanwhile has nothing left to stop.
        with suppress(SessionTurnConflictError):
            await attachment.request(
                "app_server/session/turn/interrupt",
                target_procedures.TurnInterruptParams(
                    session_id=session_id,
                    expected_turn_id=turn_id,
                    reason=_LEFT_TURN_INTERRUPTED,
                ),
                target_procedures.TurnInterruptResponse,
            )
            return True
        return False


def _ended_since(turns: Page[TurnState] | None, since: int) -> bool:
    """Whether the latest Turn ended, from ``since`` on, as a left one: the
    reopen that interrupts the left Turns ends them before they run.

    An earlier reopen ended it before ``since``.
    """
    latest = turns.items[-1] if turns is not None and turns.items else None
    return (
        latest is not None
        and isinstance(latest.termination, CancelledTermination)
        and latest.termination.reason == _LEFT_TURN_INTERRUPTED
        and (latest.completed_at or 0) >= since
    )


async def _interrupt_left_turns(
    attachment: LocalManagerAttachment, turns: list[tuple[str, str]]
) -> bool:
    """End each ``(Session, Turn)`` a stopped process left running; whether
    any was still running.
    """
    ended = False
    for session_id, turn_id in turns:
        ended = await _interrupt_left_turn(attachment, session_id, turn_id) or ended
    return ended


def _saved_session_ids(sessions: Path) -> list[str]:
    if not sessions.is_dir():
        return []
    return [
        folder.name
        for folder in sessions.iterdir()
        if (folder / TARGET_JOURNAL).is_file()
    ]


def _log_removal_failure(function: object, path: str, exc: BaseException) -> None:
    if isinstance(exc, FileNotFoundError):
        return
    logger.warning(
        "Could not remove %s of a deleted target Session", path, exc_info=exc
    )


def _materialized_skills(
    derived: SessionConfig, plugins: Any | None
) -> tuple[list[MaterializedSkillDefinition], str | None]:
    """The skills the model is offered: ``derived``'s, then ``plugins``'."""
    skills = [
        MaterializedSkillDefinition(
            name=skill.name, description=skill.description, path=skill.path
        )
        for skill in derived.core.capabilities.skills
    ]
    seen = {skill.name for skill in skills}
    skills.extend(s for s in _plugin_skills(plugins) if s.name not in seen)
    fingerprint = calculate_skill_catalog_fingerprint(skills) if skills else None
    return skills, fingerprint


def _agent_config(
    context: UnifiedSessionContext,
    derived: SessionConfig,
    *,
    workdir: str,
    mcp: TargetSessionMCP | None = None,
    connectors: TargetSessionConnectors | None = None,
    plugins: Any | None = None,
) -> tuple[AgentConfig, str]:
    """The Agent a Session starts with, or switches its model to, and its provider.

    Its MCP servers are ``mcp``'s, which the binding serves. Programmatic tool
    calling is on, as on local Sessions: background processes and subagents
    need it, and Vibe's settings turn them off. Subagents keep Vibe's limits:
    one level, and ``max_concurrent_subagents`` Turns at once; the agents
    folders' agent types are declared as ``subagents`` (``_subagent_configs``).
    The approval gate decides
    every permission-checked call. ``derived`` is the configuration being
    applied: its provider,
    models, their settings, output caps, windows and thresholds, and the
    instructions of ``workdir``, the folder its tools run in. It is read
    instead of the shared config, which a value from the server only holds
    once the Session runs it.
    """
    config = context.config_orchestrator.config
    provider = _provider_config(context, derived)
    models = _models_on(provider, derived, _compaction_window(context, derived))
    skills, skill_catalog_fingerprint = _materialized_skills(derived, plugins)
    agent = AgentConfig(
        completion=models.completion,
        # Vibe's compaction model, the agent's own unless the config names
        # another: without it, compaction would run on ``completion`` and
        # inherit the agent's cap.
        compaction_completion=models.compaction_completion,
        auto_compact_threshold=models.auto_compact_threshold,
        name="vibe",
        instructions=derived.core.system_instructions,
        workdir=workdir,
        sandbox_access="full",
        first_output_timeout_seconds=config.api_timeout,
        # 0 means "as long as the whole request may take".
        stream_idle_timeout_seconds=config.api_stream_idle_timeout
        or config.api_timeout,
        bash_timeout=_bash_timeout(derived),
        skills=skills,
        skill_catalog_fingerprint=skill_catalog_fingerprint,
        builtins={
            "skills": True,
            "subagents": config.enable_subagents,
            "background_processes": config.enable_background_processes,
        },
        # Vibe's limits on local Sessions: one level of subagents, and at most
        # this many of them running a Turn at once.
        subagent_policy=SubagentPolicy(
            max_depth=1, concurrent_child_turn_limit=config.max_concurrent_subagents
        )
        if config.enable_subagents
        else None,
        subagents=_subagent_configs(
            context, derived, _Root(skills=skills if skills else None)
        )
        if config.enable_subagents
        else {},
        permission_policy=PermissionPolicy.model_validate(TARGET_PERMISSION_POLICY),
        hooks=(
            target_hook_definitions(
                hooks, client_hooks=getattr(context, "client_hooks", None)
            )
            if (hooks := getattr(context, "hooks", None)) is not None
            else []
        ),
        mcps={} if mcp is None else mcp.sources(),
        connectors=None if connectors is None else connectors.agent_configuration(),
    )
    return agent, provider.name


def _bash_timeout(derived: SessionConfig) -> BashTimeout | None:
    """The command tool's default and maximum timeouts for a target Session."""
    timeout = derived.core.settings.tools.bash_timeout
    if timeout is None:
        return None
    return BashTimeout(
        default_seconds=timeout.default_seconds, max_seconds=timeout.max_seconds
    )


@dataclass(frozen=True, slots=True)
class _Root:
    """What a root Session's agent types are measured against: the skills it
    runs (None when it runs none), as the Session runs them now.
    """

    skills: Sequence[MaterializedSkillDefinition] | None


def _subagent_configs(
    context: UnifiedSessionContext,
    derived: SessionConfig,
    root: _Root,
    *,
    plugins: Any | None = None,
) -> dict[str, SubagentConfig]:
    """The agent types of the user's and the project's agents folders, as the
    target runtime's subagent configurations, by name.

    Resolved as a local Session's bind resolves them, through the Session's
    plugin provider. A profile on ``provider``'s model, or on none, takes the
    root's completion; one on another model takes its own, on its own
    provider. Each subagent compacts on its own completion: the target runtime
    gives it no compaction model of its root's. An agent file Vibe rejects is
    not declared, so spawning it fails as an unknown configuration; neither is
    one whose provider a target Session cannot run. A subagent can only narrow
    the ``root``'s skills.
    """
    profiles = context.plugin_provider.agent_types(
        plugins if plugins is not None else context.plugins
    ).agent_profiles
    configs: dict[str, SubagentConfig] = {}
    for profile in profiles:
        try:
            configs[profile.agent_type] = _subagent_config(
                profile, context, derived, root
            )
        except (SessionBackendError, ValueError):
            # A provider a target Session cannot run, or a profile the target's
            # models refuse (a ``ValidationError`` is a ``ValueError``).
            logger.warning(
                "Agent type %r is not offered on target Sessions",
                profile.agent_type,
                exc_info=True,
            )
    return configs


def _subagent_config(
    profile: DeclaredAgentTypeProfile,
    context: UnifiedSessionContext,
    derived: SessionConfig,
    root: _Root,
) -> SubagentConfig:
    """One agent type: its description, its instructions with the shell
    guidance the local runtime gives a declared child, its model, and its
    background processes when its tool rules leave none.
    """
    tools = derived.core.settings.tools
    instructions = (
        with_shell_guidance(
            profile.instructions,
            background_processes=tools.background_processes.mode == "enabled",
            command_environment=tools.command_environment.mode,
        )
        if profile.instructions is not None
        else derived.core.system_instructions
    )
    fields: dict[str, Any] = {
        "description": profile.description,
        "instructions": instructions,
        "mcps": {},
        "connectors": None,
    }
    route = profile.completion
    if route is not None:
        # A route without a provider runs on the configuration's active model's
        # provider, the one ``completion_route`` leaves out, which may not be
        # the provider the Session keeps running.
        session = context.config_orchestrator.config
        name = (
            route.provider.provider
            if route.provider is not None
            else session.get_provider_for_model(session.get_active_model()).name
        )
        provider_config = next(
            (
                known
                for known in context.config_orchestrator.config.providers
                if known.name == name
            ),
            None,
        )
        if provider_config is None:
            raise ValueError(f"Provider '{name}' not found in configuration.")
        facts = route.model_facts
        limits = derived.local
        fields["completion"] = _limited(
            _completion(provider_config, route.model),
            max_tokens=_held_cap(limits.agent_max_tokens, route.model, limits),
            context_window=None if facts is None else facts.context_window,
            max_images=_max_images(route, "max_images"),
        )
        # Checked as the target checks a Session's subagents, so a setting it
        # refuses takes only this type out, not the whole write.
        parse_completion_config(fields["completion"])
        if facts is not None:
            fields["auto_compact_threshold"] = facts.compaction_threshold
    if root.skills is not None and (profile.enabled_skills or profile.disabled_skills):
        # The root's skills its ``enabled_skills`` or ``disabled_skills`` keep,
        # as a local declared child's; without either it inherits them all.
        fields["skills"] = [
            skill for skill in root.skills if profile.allows_skill(skill.name)
        ]
    if profile.tool_ceiling.get("process.start", "deny") == "deny":
        fields["builtins"] = SubagentBuiltinsConfig(background_processes=False)
    return SubagentConfig(**fields)


def _declared_routes_of(
    context: Callable[[], UnifiedSessionContext],
) -> Callable[[], list[LocalModelRoute]]:
    """The models the agents folders' agent types run on, besides the
    Session's, read from the Session's current ``context`` at each call.
    """
    agent_types = AgentTypesCache()
    # Kept once a reload drops their agent type: a subagent of that type that
    # still runs keeps its model's price.
    seen: dict[str, LocalModelRoute] = {}

    def declared() -> list[LocalModelRoute]:
        seen.update(
            (route.model, route) for route in _declared_routes(agent_types(context()))
        )
        return list(seen.values())

    return declared


def _declared_routes(declared: SessionPluginProjection) -> list[LocalModelRoute]:
    """The models the agents folders' agent types run on, besides the Session's."""
    return [
        profile.completion.model
        for profile in declared.agent_profiles
        if profile.completion is not None
    ]


def _held_cap(
    cap: int | None, route: LocalModelRoute, limits: LocalRuntimeAdapterConfig
) -> int | None:
    """``cap`` held to the model's bounds, as the local runtime holds it per request.

    The bounds are the model's max output, the room its window leaves above the
    compaction threshold, and the Session's own limit; an unknown one bounds
    nothing. Without ``cap``, the Session's own limit is sent as is, as the local
    runtime sends it. The target runtime sends ``max_tokens`` as written.
    """
    if cap is None:
        return limits.max_tokens
    for bound in (route.max_output_tokens, route.output_room, limits.max_tokens):
        if bound is not None:
            cap = min(cap, bound)
    return cap


@dataclass(frozen=True, slots=True)
class _ModelFields:
    """What a model write sets on a target Session's Agent."""

    completion: dict[str, JsonValue]
    compaction_completion: dict[str, JsonValue]
    auto_compact_threshold: int | None

    def update(self) -> dict[str, JsonValue]:
        """The fields as an ``AgentConfig`` update; an unknown threshold clears
        the previous model's, as the start leaves it unset.
        """
        return {
            "completion": self.completion,
            "compaction_completion": self.compaction_completion,
            "auto_compact_threshold": self.auto_compact_threshold,
        }


def _model_fields(
    derived: SessionConfig, completion_type: str | None, compaction_window: int | None
) -> _ModelFields:
    """What a model write sets: the agent's and the compaction model's
    ``completion`` keys (each model, its thinking level and sampling, its cap
    and its window) and the compaction threshold, as the local runtime applies
    them.

    The window and threshold are Vibe's, which clients show: a threshold fitted
    to Vibe's window can fall outside the range of the window the target would
    find, which fails the write.
    """
    limits = derived.local
    context = derived.core.settings.context
    facts = context.model_facts
    agent_cap = _held_cap(limits.agent_max_tokens, limits.active_model, limits)
    compaction_cap = _held_cap(
        limits.compaction_max_tokens, limits.compaction_model, limits
    )
    return _ModelFields(
        completion=_limited(
            _route_fields(limits.active_model, completion_type),
            max_tokens=agent_cap,
            context_window=facts.context_window,
            input_modalities=_input_modalities(facts),
            max_images=_max_images(derived, "active_model_max_images"),
        ),
        compaction_completion=_limited(
            _route_fields(limits.compaction_model, completion_type),
            max_tokens=compaction_cap,
            context_window=compaction_window,
            input_modalities=_input_modalities(facts, context),
            max_images=_max_images(derived, "compaction_model_max_images"),
        ),
        auto_compact_threshold=facts.compaction_threshold,
    )


def _provider_config(
    context: UnifiedSessionContext, derived: SessionConfig
) -> ProviderConfig:
    """The provider ``derived`` runs its models on, from the folder's config."""
    name = derived.local.provider
    provider = next(
        (
            known
            for known in context.config_orchestrator.config.providers
            if known.name == name
        ),
        None,
    )
    if provider is None:
        raise ValueError(f"Provider '{name}' not found in configuration.")
    return provider


def _models_on(
    provider: ProviderConfig, derived: SessionConfig, compaction_window: int | None
) -> _ModelFields:
    """``_model_fields`` with ``provider``'s type, endpoint and credential
    variable: what a start, or a move to another provider, writes.
    """
    limits = derived.local
    models = _model_fields(derived, _completion_type(provider), compaction_window)
    return replace(
        models,
        completion={**_completion(provider, limits.active_model), **models.completion},
        compaction_completion={
            **_completion(provider, limits.compaction_model),
            **models.compaction_completion,
        },
    )


def _compaction_window(
    context: UnifiedSessionContext, derived: SessionConfig
) -> int | None:
    """The compaction model's window: the agent's when it is the same model.

    A separate one is read from the config, as the start reads it: Vibe's
    derivation carries no compaction model window.
    """
    limits = derived.local
    if limits.compaction_model.model == limits.active_model.model:
        return derived.core.settings.context.model_facts.context_window
    return context.config_orchestrator.config.get_compaction_model().max_context_length


def _route_fields(
    route: LocalModelRoute, completion_type: str | None
) -> dict[str, JsonValue]:
    """``route``'s model, thinking level and sampling in ``completion_type``'s
    keys, where the local runtime sends them and the target's config takes
    them.

    The level goes out as written, "off" included, as the local runtime sends
    it; the target fits it to the model.
    """
    fields: dict[str, JsonValue] = {"model": route.model}
    if completion_type is None:
        return fields
    if completion_type in {"anthropic", "vertex_anthropic"}:
        fields["thinking"] = route.thinking
        # The target's Vertex AI config takes no sampling settings.
        if route.top_p is not None and completion_type == "anthropic":
            fields["top_p"] = route.top_p
        return fields
    fields["reasoning_effort"] = route.thinking
    if _sampled(completion_type, route):
        fields["temperature"] = route.temperature
        if route.top_p is not None:
            fields["top_p"] = route.top_p
    return fields


def _sampled(completion_type: str, route: LocalModelRoute) -> bool:
    """Whether the model takes sampling settings: on the Responses API, only
    the models before reasoning do.
    """
    return completion_type != "openai_responses" or route.model.startswith(
        _RESPONSES_SAMPLED_MODELS
    )


def _commands(
    session: TargetRuntimeSession,
    transport: TargetSessionApiTransport,
    *,
    turn_limit: Callable[[], int | None],
) -> SessionApiCommands:
    """The Session's commands; its fit check writes models through them."""
    commands = SessionApiCommands.for_target(
        session,
        transport,
        approval_transport(transport),
        partial(_written_model, session, transport, turn_limit),
    )
    session.check_by_writing = commands.write_target_model
    session.write_mcps = commands.write_mcps
    session.write_connectors = commands.write_connectors
    session.write_hooks = commands.write_hooks
    return commands


def _written_model(
    session: TargetRuntimeSession,
    transport: TargetSessionApiTransport,
    turn_limit: Callable[[], int | None],
    derived: SessionConfig,
) -> TargetModelWrite | None:
    """The model fields a configuration ``derived`` writes to ``session``,
    under the keys of the completion type it runs; None when it writes none.

    A model of another provider moves the Session to that provider: the
    write also names its type, endpoint and credential variable, for the
    compaction model too. One saved without its provider record
    keeps the provider and models it runs, and takes only their settings:
    which model names that provider serves is unknown. A configuration that changes the model settings of one it
    cannot take is refused, so the pick is not answered as applied; one
    that changes none of them writes nothing, so a write of other settings
    goes through.
    """
    # The model settings only: a model of the provider the Session runs keeps
    # that provider's settings, so a provider setting changed since then, even
    # one the target cannot run, does not fail an apply. The context of the
    # folder the Session runs in, which a move changes.
    context = session.context
    window = _compaction_window(context, derived)
    plugin_provider = context.plugin_provider
    bound_plugins = (
        plugin_provider.bound(session.session_id)
        if plugin_provider is not None
        else None
    ) or context.plugins
    derived_skills, derived_skill_fingerprint = _materialized_skills(
        derived, bound_plugins
    )

    def moved_models() -> _ModelFields:
        try:
            return _models_on(_provider_config(context, derived), derived, window)
        except (SessionBackendError, ValueError) as exc:
            # A provider the target cannot run, or one the folder's config no
            # longer has: refused as any model it cannot take, so a pick parked
            # during a Turn is dropped.
            raise HarnessConfigurationRejectedError(str(exc)) from exc

    if not transport.started:
        # ``start`` writes what changed while it ran; a move it could not
        # write is refused now, not answered as applied.
        if session.provider not in {None, derived.local.provider}:
            moved_models()
        return None

    def write(current: RunningAgentHarnessState) -> Mapping[str, JsonValue]:
        running = current.completion
        completion_type = cast(str | None, running.get("type"))
        provider, kept = session.provider, session.derived
        if provider is not None and provider != derived.local.provider:
            moved = moved_models()
            return {
                **moved.update(),
                **skills_fields(current),
                **subagents(current),
                "max_iterations": turn_limit(),
            }
        fields = _model_fields(derived, completion_type, window).update()
        if provider == derived.local.provider or (
            provider is None
            and running.get("model") == derived.local.active_model.model
            and _models_of(derived) == _models_of(kept)
        ):
            return {
                **fields,
                **skills_fields(current),
                **subagents(current),
                "max_iterations": turn_limit(),
            }
        if (
            fields
            != _model_fields(
                kept, completion_type, _compaction_window(context, kept)
            ).update()
        ):
            raise model_change_refusal()
        return {
            **skills_fields(current),
            **subagents(current),
            "max_iterations": turn_limit(),
        }

    def skills_fields(current: RunningAgentHarnessState) -> dict[str, JsonValue]:
        if not current.builtins.skills:
            return {}
        return {
            "skills": [skill.model_dump(mode="json") for skill in derived_skills],
            "skill_catalog_fingerprint": derived_skill_fingerprint,
        }

    def subagents(current: RunningAgentHarnessState) -> dict[str, JsonValue]:
        # The agent types as the agents folders declare them now: an edited
        # agent file reaches the Session between Turns, with the rest of the
        # settings. A Session started without subagents keeps them off; their
        # skills are the root's as it runs them.
        if not current.builtins.subagents:
            return {}
        root = _Root(
            skills=derived_skills
            if current.builtins.skills and derived_skills
            else None
        )
        return {
            "subagents": {
                name: config.model_dump(mode="json", exclude_unset=True)
                for name, config in _subagent_configs(
                    context, derived, root, plugins=bound_plugins
                ).items()
            }
        }

    return write


def _models_of(config: SessionConfig) -> tuple[str, str, str]:
    """The provider and the models ``config`` names."""
    limits = config.local
    return (limits.provider, limits.active_model.model, limits.compaction_model.model)


async def _write_move(
    attachment: LocalManagerAttachment, session_id: str, agent: AgentConfig
) -> None:
    """Move a Session that just started to ``agent``'s folder: the
    ``config/write`` an open Session's move sends.
    """
    with session_refusals(session_id):
        await attachment.request(
            "app_server/session/config/write",
            target_procedures.ConfigWriteParams(session_id=session_id, config=agent),
            target_procedures.ConfigWriteResponse,
        )


async def _no_active_turn() -> str | None:
    return None


def _last_event_id(record: LocalSessionRecord | None) -> str | None:
    return record.events[-1].event_id if record is not None and record.events else None


def _record_reopen_notices(
    record: LocalSessionRecord | None, *, since_event_id: str | None, opened_at: int
) -> tuple[RunningNoticeEvent, ...]:
    if record is None:
        return ()
    return _reopen_notice_events(
        record.events, since_event_id=since_event_id, opened_at=opened_at
    )


def _reopen_notice_events(
    events: Sequence[Any], *, since_event_id: str | None, opened_at: int
) -> tuple[RunningNoticeEvent, ...]:
    start = 0
    if since_event_id is not None:
        for i in range(len(events) - 1, -1, -1):
            if events[i].event_id == since_event_id:
                start = i + 1
                break
        else:
            since_event_id = None
    out: list[RunningNoticeEvent] = []
    for event in events[start:]:
        if since_event_id is None and event.emitted_at < opened_at:
            continue
        payload = event.payload
        if isinstance(payload, TargetNoticeEvent):
            out.append(
                RunningNoticeEvent(message=payload.message, details=payload.details)
            )
    return tuple(out)


def _input_modalities(facts: object, context: object = None) -> list[JsonValue] | None:
    modalities = getattr(context, "compaction_model_input_modalities", None) or getattr(
        facts, "input_modalities", None
    )
    return None if modalities is None else list[JsonValue](modalities)


def _max_images(source: object, attr: str) -> int | None:
    value = getattr(source, attr, None)
    return value if isinstance(value, int) else None


def _with_window(
    completion: Mapping[str, JsonValue],
    window: int | None,
    input_modalities: list[JsonValue] | None = None,
    max_images: int | None = None,
) -> dict[str, JsonValue]:
    base = {
        k: v
        for k, v in completion.items()
        if k not in {"context_window", "input_modalities", "max_images"}
    }
    return _limited(
        base,
        context_window=window,
        input_modalities=input_modalities,
        max_images=max_images,
    )


async def _sync_context_limits(
    attachment: LocalManagerAttachment,
    session_id: str,
    context: UnifiedSessionContext,
    derived: SessionConfig,
    *,
    turn_limit: int | None,
    plugins: Any | None,
) -> None:
    """Apply the current context window, compaction threshold, turn limit and
    skills (with ``plugins``') on resume.
    """
    settings_ctx = derived.core.settings.context
    facts = settings_ctx.model_facts
    compaction_window = _compaction_window(context, derived)
    current_hooks: list[Any] | None = None
    try:
        async with target_refusals(session_id, _no_active_turn):
            current = (
                await attachment.request(
                    "app_server/session/config/read",
                    target_procedures.ConfigReadParams(session_id=session_id),
                    target_procedures.ConfigReadResponse,
                )
            ).config
            current_hooks = list(current.hooks)
            updates: dict[str, Any] = {
                "completion": _with_window(
                    current.completion,
                    facts.context_window,
                    _input_modalities(facts),
                    _max_images(derived, "active_model_max_images"),
                ),
                "compaction_completion": (
                    None
                    if current.compaction_completion is None
                    else _with_window(
                        current.compaction_completion,
                        compaction_window,
                        _input_modalities(facts, settings_ctx),
                        _max_images(derived, "compaction_model_max_images"),
                    )
                ),
                "auto_compact_threshold": facts.compaction_threshold,
                "max_iterations": turn_limit,
            }
            if (hooks := getattr(context, "hooks", None)) is not None:
                updates["hooks"] = target_hook_definitions(
                    hooks, client_hooks=getattr(context, "client_hooks", None)
                )
            derived_skills: list[MaterializedSkillDefinition] = []
            if current.builtins.skills:
                derived_skills, derived_skill_fingerprint = _materialized_skills(
                    derived, plugins
                )
                current_skills = [
                    (s.name, s.description, getattr(s, "path", None))
                    for s in current.skills
                ]
                if (
                    [(s.name, s.description, s.path) for s in derived_skills]
                    != current_skills
                    or derived_skill_fingerprint != current.skill_catalog_fingerprint
                ):
                    updates["skills"] = derived_skills
                    updates["skill_catalog_fingerprint"] = derived_skill_fingerprint
            if (
                current.builtins.subagents
                and getattr(context, "plugin_provider", None) is not None
            ):
                updates["subagents"] = _subagent_configs(
                    context,
                    derived,
                    _Root(skills=derived_skills or None),
                    plugins=plugins,
                )
            updated = current.model_copy(update=updates)
            if updated == current:
                return
            await attachment.request(
                "app_server/session/config/write",
                target_procedures.ConfigWriteParams(
                    session_id=session_id, config=updated
                ),
                target_procedures.ConfigWriteResponse,
            )
    except HarnessConfigurationRejectedError as exc:
        requested = _requested_client_hook_definitions(context)
        installed = (
            []
            if current_hooks is None
            else _installed_client_hook_definitions(current_hooks)
        )
        if (current_hooks is None and requested) or (
            current_hooks is not None and installed != requested
        ):
            raise _client_hook_resume_conflict(requested, installed) from exc
        logger.warning(
            "Target Session %s kept its saved context limits on resume",
            session_id,
            exc_info=True,
        )


def _requested_client_hook_definitions(context: UnifiedSessionContext) -> list[Any]:
    client_hooks = getattr(context, "client_hooks", None)
    hooks = getattr(context, "hooks", None)
    if client_hooks is None or not client_hooks.specs or hooks is None:
        return []
    return [
        definition
        for definition in target_hook_definitions(hooks, client_hooks=client_hooks)
        if definition.name.startswith("client:")
    ]


def _open_session_files(journal: Path) -> LocalSessionFiles:
    policy = manager_residency_kwargs().get("residency_policy")
    if policy is None:
        return LocalSessionFiles(journal)
    return LocalSessionFiles(
        journal, resident_history_bytes=policy.resident_history_bytes
    )


@contextmanager
def _saved_hook_journal_refusals(
    member_id: str, *, is_subagent: bool
) -> Iterator[None]:
    """Map control-plane and filesystem read errors during saved-journal hook
    preflight to clean client errors (fail-closed without leaking an unhandled 500).
    """
    try:
        with session_refusals(member_id):
            yield
    except OSError as exc:
        label = "Subagent session" if is_subagent else "Session"
        raise SessionBackendError(
            ProtocolErrorCode.CONFLICT,
            f"{label} '{member_id}' has an unreadable saved journal.",
        ) from exc


async def _read_saved_child_conflict(
    sessions_dir: Path,
    child_id: str,
    requested: Sequence[Any],
    *,
    state: RuntimeSessionState | None = None,
    state_loaded: bool = False,
) -> list[Any] | None:
    child_journal = sessions_dir / child_id / TARGET_JOURNAL
    with _saved_hook_journal_refusals(child_id, is_subagent=True):
        child_snap, _ = await load_reopen_snapshot(child_journal, child_id)
        if not state_loaded:
            state = await load_reopen_state(child_journal, child_id)
    if child_snap is None and state is None:
        return None
    return _saved_member_hook_conflict(child_snap, state, requested)


def _raise_for_unreadable_running_child(
    unreadable: tuple[str, UnreadableChildReason],
) -> None:
    child_id, reason = unreadable
    if reason == "missing":
        raise SessionBackendError(
            ProtocolErrorCode.NOT_FOUND,
            f"Subagent session '{child_id}' is missing its saved journal.",
        )
    if reason == "in_use":
        raise SessionBackendError(
            ProtocolErrorCode.CONFLICT,
            f"Subagent session '{child_id}' is already open in another process.",
        )
    if reason == "lock_unreadable":
        raise SessionBackendError(
            ProtocolErrorCode.CONFLICT,
            f"Subagent session '{child_id}' has an unreadable session lock.",
        )
    raise SessionBackendError(
        ProtocolErrorCode.CONFLICT,
        f"Subagent session '{child_id}' has an unreadable saved journal.",
    )


async def _verify_saved_children_without_root_lock(
    sessions_dir: Path,
    initial_child_ids: Sequence[str],
    requested: Sequence[Any],
    *,
    verified_children: set[str] | None = None,
) -> None:
    pending = list(initial_child_ids)
    seen = set(initial_child_ids)
    while pending:
        child_id = pending.pop(0)
        child_journal = sessions_dir / child_id / TARGET_JOURNAL
        with _saved_hook_journal_refusals(child_id, is_subagent=True):
            child_snap, _ = await load_reopen_snapshot(child_journal, child_id)
            state = await load_reopen_state(child_journal, child_id)
        if child_snap is not None or state is not None:
            if (
                conflict := _saved_member_hook_conflict(child_snap, state, requested)
            ) is not None:
                raise _subagent_client_hook_resume_conflict(requested, conflict)
        if verified_children is not None:
            verified_children.add(child_id)
        if state is None:
            continue
        for child in state.children.values():
            if not isinstance(child, RunningChild | IdleChild | FailedChild):
                continue
            nested_id = str(child.session_id)
            if nested_id not in seen:
                seen.add(nested_id)
                pending.append(nested_id)


async def _first_saved_child_hook_conflict(
    sessions_dir: Path,
    children: Sequence[tuple[str, RuntimeSessionState | None]],
    requested: Sequence[Any],
    *,
    verified_children: set[str] | None = None,
) -> list[Any] | None:
    for child_id, child_state in children:
        if (
            conflict := await _read_saved_child_conflict(
                sessions_dir, child_id, requested, state=child_state, state_loaded=True
            )
        ) is not None:
            return conflict
        if verified_children is not None:
            verified_children.add(child_id)
    return None


async def _verify_resident_and_saved_children_before_reopen(
    manager: Any,
    sessions_dir: Path | None,
    session_id: str,
    record: Any,
    tree: Sequence[Any],
    requested: Sequence[Any],
    *,
    check_saved_children: bool = True,
    verified_children: set[str] | None = None,
) -> None:
    checked: set[str] = {session_id}
    any_resident_client_hooks = bool(
        _installed_client_hook_definitions(
            record.agent_config.hooks if record.agent_config is not None else ()
        )
    )
    for member in tree:
        if member.session_id == session_id:
            continue
        checked.add(member.session_id)
        hooks = member.agent_config.hooks if member.agent_config is not None else ()
        installed = _installed_client_hook_definitions(hooks)
        if installed:
            any_resident_client_hooks = True
        if installed != list(requested):
            raise _subagent_client_hook_resume_conflict(requested, installed)
    if (
        not getattr(record, "has_children", False)
        or sessions_dir is None
        or (not check_saved_children and not any_resident_client_hooks)
    ):
        return
    if not isinstance(manager, LocalSessionManager):
        return
    attachment = LocalSessionTransport.attach(manager)
    try:
        pending = [session_id]
        seen = {session_id}
        while pending:
            parent_id = pending.pop(0)
            for item in await _list_subagents_via_session_api(attachment, parent_id):
                child_id = item.session.id
                if child_id in seen:
                    continue
                seen.add(child_id)
                pending.append(child_id)
                if child_id in checked:
                    continue
                if (
                    conflict := await _read_saved_child_conflict(
                        sessions_dir, child_id, requested
                    )
                ) is not None:
                    raise _subagent_client_hook_resume_conflict(requested, conflict)
                if verified_children is not None:
                    verified_children.add(child_id)
    finally:
        await attachment.close()


async def _list_subagents_via_session_api(
    attachment: LocalManagerAttachment, parent_id: str
) -> list[Any]:
    items: list[Any] = []
    cursor: str | None = None
    while True:
        page_resp = await attachment.request(
            "app_server/subagents/list",
            target_procedures.SubagentsListParams(
                parent_session_id=parent_id, page=ListPageRequest(cursor=cursor)
            ),
            target_procedures.SubagentsListResponse,
        )
        items.extend(page_resp.items)
        cursor = page_resp.next_cursor
        if cursor is None:
            return items


async def _verify_child_client_hooks(
    attachment: LocalManagerAttachment, child_id: str, requested: Sequence[Any]
) -> None:
    try:
        async with target_refusals(child_id, _no_active_turn):
            current = (
                await attachment.request(
                    "app_server/session/config/read",
                    target_procedures.ConfigReadParams(session_id=child_id),
                    target_procedures.ConfigReadResponse,
                )
            ).config
    except HarnessConfigurationRejectedError as exc:
        raise _subagent_client_hook_resume_conflict(requested, ()) from exc
    installed = _installed_client_hook_definitions(current.hooks)
    if installed != list(requested):
        raise _subagent_client_hook_resume_conflict(requested, installed)


def _resident_member_has_pending_non_turn_work(sessions: Any, member: Any) -> bool:
    worker_fn = getattr(sessions, "worker", None)
    worker = worker_fn(member.session_id) if callable(worker_fn) else None
    rt_fn = getattr(worker, "runtime_state", None)
    if callable(rt_fn):
        rt_state = rt_fn()
        if isinstance(rt_state, RuntimeSessionState):
            return _saved_state_has_non_turn_active_work(rt_state)
    if member.state is not None:
        return any(
            proc.status == "running"
            for proc in getattr(member.state, "background_processes", ())
        )
    return False


def _saved_state_has_non_turn_active_work(state: RuntimeSessionState) -> bool:
    """Whether a target RuntimeSessionState has pending non-turn work."""
    return bool(
        state.pending_actions
        or state.pending_command is not None
        or state.pending_inputs
        or state.pending_session_commands
        or state.pending_result_turns
        or state.pending_source_receipt_keys
        or state.pending_capability_context_messages
        or state.event_outbox
        or state.abandonment_outbox
        or has_pending_child_operations(state)
        or any(
            isinstance(child, RunningChild | ProvisioningChild)
            for child in state.children.values()
        )
        or BackgroundProcessSupervisor.needs_polling(
            state.process_records, state.abandoned_process_starts
        )
        or BackgroundProcessSupervisor.pending_notifications(state.process_records)
    )


def _saved_state_has_active_work(state: RuntimeSessionState) -> bool:
    """Whether a cold target RuntimeSessionState has unfinished work to resume.

    Unlike ``RuntimeSessionState.has_work_to_resume()`` (which also returns
    True for historical ``IdleChild``/``FailedChild`` entries and completed
    ``process_records``), this checks only active or pending work so an idle
    session that previously ran a subagent or background command can rebind
    client hooks on cold resume.
    """
    return bool(
        state.event_producer.active_turn is not None
        or state.turns_to_drive
        or _saved_state_has_non_turn_active_work(state)
    )


@dataclass(frozen=True, slots=True)
class _JournalHookName:
    name: str


def _journal_client_hook_ids(state: RuntimeSessionState) -> list[str]:
    return [
        binding.id
        for binding in state.config.capabilities.hook_bindings
        if binding.id.startswith("client:")
    ]


def _saved_member_hook_conflict(
    snapshot: Any, state: RuntimeSessionState | None, requested: Sequence[Any]
) -> list[Any] | None:
    requested_names = [hook.name for hook in requested]
    journal_ids = None if state is None else _journal_client_hook_ids(state)
    if snapshot is None:
        if journal_ids or requested:
            return [_JournalHookName(bid) for bid in (journal_ids or ())]
        return None
    installed = _installed_client_hook_definitions(snapshot.agent_config.hooks)
    if installed != list(requested):
        return installed
    if journal_ids is not None and journal_ids != requested_names:
        return [_JournalHookName(bid) for bid in journal_ids]
    return None


def _record_ever_had_client_hooks(record: Any) -> bool:
    if _record_client_hook_definitions(record):
        return True
    start_params = getattr(record, "start_params", None)
    start_cfg = getattr(start_params, "agent_config", None)
    return start_cfg is not None and bool(
        _installed_client_hook_definitions(start_cfg.hooks)
    )


def _context_has_hooks(context: UnifiedSessionContext) -> bool:
    hooks = getattr(context, "hooks", None)
    client_hooks = getattr(context, "client_hooks", None)
    return bool(
        (hooks is not None and hooks.specs)
        or (client_hooks is not None and client_hooks.specs)
    )


def _record_client_hook_definitions(record: Any) -> list[Any]:
    agent_config = getattr(record, "agent_config", None)
    hooks = agent_config.hooks if agent_config is not None else ()
    return _installed_client_hook_definitions(hooks)


def _installed_client_hook_definitions(hooks: Sequence[Any]) -> list[Any]:
    return [hook for hook in hooks if hook.name.startswith("client:")]


def _client_hook_conflict_detail(
    requested: Sequence[Any], installed: Sequence[Any]
) -> str:
    names = ", ".join(hook.name for hook in (requested or installed))
    if [h.name for h in installed] != [h.name for h in requested] and sorted(
        h.name for h in installed
    ) == sorted(h.name for h in requested):
        return f"hook order differs ({names})"
    return f"registered hooks differ ({names})"


def _client_hook_resume_conflict(
    requested: Sequence[Any], installed: Sequence[Any]
) -> SessionBackendError:
    detail = _client_hook_conflict_detail(requested, installed)
    return SessionBackendError(
        ProtocolErrorCode.CONFLICT,
        "Cannot resume a session with active work when client hooks differ "
        f"from the session's saved bindings ({detail}); interrupt or settle "
        "the session before changing client hooks.",
        expected=True,
    )


def _subagent_client_hook_resume_conflict(
    requested: Sequence[Any], installed: Sequence[Any]
) -> SessionBackendError:
    detail = _client_hook_conflict_detail(requested, installed)
    return SessionBackendError(
        ProtocolErrorCode.CONFLICT,
        "Cannot resume a session with existing subagents when client hooks "
        f"differ from saved subagent bindings ({detail}); resume with the "
        "saved hook bindings in their original order, or start a new session.",
        expected=True,
    )


async def _ensure_target_resume_client_hooks(
    attachment: LocalManagerAttachment, session_id: str, context: UnifiedSessionContext
) -> None:
    """Refuse resuming an active-turn target session when client hooks do not match in order."""
    requested = _requested_client_hook_definitions(context)
    current = (
        await attachment.request(
            "app_server/session/config/read",
            target_procedures.ConfigReadParams(session_id=session_id),
            target_procedures.ConfigReadResponse,
        )
    ).config
    installed = _installed_client_hook_definitions(current.hooks)
    if installed != requested:
        raise _client_hook_resume_conflict(requested, installed)


async def _run_start_steps(
    session_id: str, steps: Mapping[str, Callable[[], Awaitable[None]]]
) -> None:
    """Run each step of a start, logging its failure, not raising it."""
    for step, run in steps.items():
        try:
            await run()
        except Exception:
            logger.warning(
                "Target Session %s started, but could not %s",
                session_id,
                step,
                exc_info=True,
            )


async def _write_picks_during_start(
    attachment: LocalManagerAttachment,
    session: TargetRuntimeSession,
    context: UnifiedSessionContext,
    agent: AgentConfig,
    derived: SessionConfig,
    provider: str,
) -> None:
    """Write a model picked while ``session`` started on ``derived`` with ``agent``,
    and pin it.

    The pick was only recorded (the Session counted as unstarted), so it is
    written before any command runs. A model of another provider moves the
    Session to that provider, as after the start.
    """
    while (picked := session.derived) is not derived:
        derived = picked
        window = _compaction_window(context, picked)
        moves = picked.local.provider != provider
        if moves:
            moved_to = _provider_config(context, picked)
            agent = _with_models(agent, _models_on(moved_to, picked, window).update())
            if agent.builtins.subagents:
                # Its agent types, as the picked config declares them.
                agent = agent.model_copy(
                    update={
                        "subagents": _subagent_configs(
                            context, picked, _Root(skills=agent.skills or None)
                        )
                    }
                )
        else:
            fields = _model_fields(
                picked, cast(str | None, agent.completion.get("type")), window
            )
            agent = _with_models(agent, fields.update())
        with session_refusals(session.session_id):
            await attachment.request(
                "app_server/session/config/write",
                target_procedures.ConfigWriteParams(
                    session_id=session.session_id, config=agent
                ),
                target_procedures.ConfigWriteResponse,
            )
        if moves and session.move_provider is not None:
            provider = session.provider = picked.local.provider
            await session.move_provider(provider)
        await session.pin_model(picked)


def _optional_client_namespaces(tools: Sequence[LocalToolDefinition]) -> frozenset[str]:
    return frozenset(
        tool.namespace
        for tool in tools
        if tool.namespace is not None
        and tool.namespace not in {VIBE_TOOL_GROUP, USER_QUESTION_GROUP}
    )


async def _start_with_required_fallback(
    attachment: LocalManagerAttachment,
    session_id: str,
    started_in: AgentConfig,
    tools: tuple[LocalToolDefinition, ...],
) -> tuple[
    target_procedures.SessionStartResponse,
    tuple[LocalToolDefinition, ...],
    HarnessConfigurationRejectedError | None,
]:
    """Start a target Session, falling back to required tools if client tools are refused."""
    try:
        with session_refusals(session_id):
            started = await attachment.request(
                "app_server/session/start",
                target_procedures.SessionStartParams(agent_config=started_in),
                target_procedures.SessionStartResponse,
            )
        return started, tools, None
    except HarnessConfigurationRejectedError as exc:
        optional = _optional_client_namespaces(tools)
        if not optional:
            raise
        required = tuple(tool for tool in tools if tool.namespace not in optional)
        with session_refusals(session_id):
            started = await attachment.request(
                "app_server/session/start",
                target_procedures.SessionStartParams(
                    agent_config=started_in.model_copy(
                        update={"tools": _target_tools(required)}
                    )
                ),
                target_procedures.SessionStartResponse,
            )
        return started, required, exc


async def _probe_refused_client_tools(
    attachment: LocalManagerAttachment,
    session_id: str,
    tools: tuple[LocalToolDefinition, ...],
    initial_error: HarnessConfigurationRejectedError,
) -> tuple[LocalToolDefinition, ...] | None:
    """Re-add accepted optional client tool groups after a required-only start."""
    optional = _optional_client_namespaces(tools)
    current: AgentConfig | None = None

    async def _try_write(candidate: Sequence[LocalToolDefinition]) -> bool:
        nonlocal current
        if current is None:
            with session_refusals(session_id):
                current = (
                    await attachment.request(
                        "app_server/session/config/read",
                        target_procedures.ConfigReadParams(session_id=session_id),
                        target_procedures.ConfigReadResponse,
                    )
                ).config
        if current is None:
            return False
        with session_refusals(session_id):
            await attachment.request(
                "app_server/session/config/write",
                target_procedures.ConfigWriteParams(
                    session_id=session_id,
                    config=current.model_copy(
                        update={"tools": _target_tools(candidate)}
                    ),
                ),
                target_procedures.ConfigWriteResponse,
            )
        return True

    probed = await probe_optional_tool_groups(
        tools,
        optional,
        try_write=_try_write,
        rejected=HarnessConfigurationRejectedError,
        session_id=session_id,
        initial_error=initial_error,
        required_written=True,
        log=logger,
    )
    return probed[0] if probed is not None else None


async def _write_tools_during_start(
    attachment: LocalManagerAttachment,
    transport: TargetSessionApiTransport,
    session_id: str,
    sent: tuple[LocalToolDefinition, ...],
) -> None:
    """Write the app server's tools declared while the Session started with ``sent``.

    They were only recorded (the Session counted as unstarted), so they are
    written before any command runs. If this write fails, the tool bridge's
    next sync writes them: ``SessionApiCommands.write_tools`` reported them
    unwritten.
    """
    while (declared := transport.declared_tools) != sent:
        sent = declared
        with session_refusals(session_id):
            current = (
                await attachment.request(
                    "app_server/session/config/read",
                    target_procedures.ConfigReadParams(session_id=session_id),
                    target_procedures.ConfigReadResponse,
                )
            ).config
            if current is None:
                return
            await attachment.request(
                "app_server/session/config/write",
                target_procedures.ConfigWriteParams(
                    session_id=session_id,
                    config=current.model_copy(update={"tools": _target_tools(sent)}),
                ),
                target_procedures.ConfigWriteResponse,
            )


def _target_tools(tools: Sequence[LocalToolDefinition]) -> list[ToolDefinition]:
    """The app server's tools as the target's ``AgentConfig.tools``."""
    return [
        ToolDefinition.model_validate(tool.model_dump(mode="json", by_alias=True))
        for tool in tools
    ]


def _with_models(agent: AgentConfig, fields: Mapping[str, JsonValue]) -> AgentConfig:
    """``agent`` with the model ``fields`` of ``_model_fields`` written over;
    those of ``_models_on`` also replace its provider.
    """
    update: dict[str, object] = {}
    for name, value in fields.items():
        if not isinstance(value, dict):
            update[name] = value
            continue
        running = getattr(agent, name) or {}
        replaced = _MODEL_KEYS | set(_ENDPOINT_KEYS) if "type" in value else _MODEL_KEYS
        update[name] = {
            **{key: kept for key, kept in running.items() if key not in replaced},
            **value,
        }
    return agent.model_copy(update=update)


_ENDPOINT_KEYS = ("type", "base_url", "api_key_env_var", "project_id", "region")
"""The ``completion`` keys that name a provider: its type, endpoint and key,
or a Vertex AI project and region.
"""

_MODEL_KEYS = frozenset({
    "model",
    "max_tokens",
    "context_window",
    "input_modalities",
    "max_images",
    "reasoning_effort",
    "thinking",
    "temperature",
    "top_p",
})
"""The ``completion`` keys ``_model_fields`` writes."""


def _limited(
    completion: dict[str, JsonValue], **limits: JsonValue
) -> dict[str, JsonValue]:
    return {
        **completion,
        **{key: value for key, value in limits.items() if value is not None},
    }


def _completion_type(provider: ProviderConfig) -> str | None:
    """The target's completion type for ``provider``; None when it has none."""
    if provider.backend == Backend.MISTRAL:
        return "mistral"
    return _COMPLETION_TYPES.get(provider.api_style)


def _completion(
    provider: ProviderConfig, route: LocalModelRoute
) -> dict[str, JsonValue]:
    """The target's completion settings for ``route`` on ``provider``: its
    endpoint and credential, and the model's settings (``_route_fields``).
    """
    completion = _endpoint(provider)
    completion_type = cast(str, completion["type"])
    return {**completion, **_route_fields(route, completion_type)}


def _endpoint(provider: ProviderConfig) -> dict[str, JsonValue]:
    """The target's completion type, endpoint and credential variable of
    ``provider``; refused for a provider a target Session cannot run.
    """
    completion_type = _completion_type(provider)
    if completion_type is None:
        target_unsupported(
            f"The '{provider.api_style}' API style of provider '{provider.name}'"
        )
    if completion_type == "mistral":
        if provider.backend != Backend.MISTRAL and not provider.api_base.rstrip(
            "/"
        ).endswith("/v1"):
            # The Mistral SDK adds /v1, where the local runtime posts to the
            # base as written.
            target_unsupported(
                f"An endpoint without /v1 for the '{provider.api_style}' API style"
                f" (provider '{provider.name}')"
            )
        completion: dict[str, JsonValue] = {"type": "mistral"}
        if provider.api_base:
            # The Mistral SDK adds the version itself.
            completion["base_url"] = provider.api_base.rstrip("/").removesuffix("/v1")
        if provider.api_key_env_var:
            completion["api_key_env_var"] = provider.api_key_env_var
    elif completion_type == "vertex_anthropic":
        refusal = target_vertex_refusal(
            provider.project_id, provider.region, provider.name
        )
        if refusal is not None:
            target_unsupported(refusal)
        # Vertex AI is called at its project's and region's endpoint, which
        # ``api_base`` does not name: the local runtime ignores it too. The
        # token is Google's, from the host's credential, not a key variable.
        completion = {
            "type": completion_type,
            "project_id": provider.project_id,
            "region": provider.region,
        }
    else:
        completion = {
            "type": completion_type,
            "base_url": provider.api_base,
            "api_key_env_var": provider.api_key_env_var,
        }
    return completion


def _written_endpoint(
    context: UnifiedSessionContext, provider: str
) -> Mapping[str, JsonValue] | None:
    """The endpoint a move to ``provider`` just wrote, from the config the
    write read; None when that provider is gone from it.
    """
    configured = next(
        (
            known
            for known in context.config_orchestrator.config.providers
            if known.name == provider
        ),
        None,
    )
    if configured is None:
        return None
    try:
        return _endpoint(configured)
    except SessionBackendError:
        return None


def _matches_endpoint(
    config: CompletionConfig, endpoint: Mapping[str, JsonValue]
) -> bool:
    # Every endpoint key, those ``_endpoint`` leaves out included: a Mistral
    # provider with no endpoint or key of its own is not every Mistral one.
    return all(
        getattr(config, key, None) == endpoint.get(key) for key in _ENDPOINT_KEYS
    )


def _matches_provider(config: CompletionConfig, provider: ProviderConfig) -> bool:
    try:
        endpoint = _endpoint(provider)
    except SessionBackendError:
        return False
    return _matches_endpoint(config, endpoint)


def _resolve_pinned_model(config: Any, pinned: str) -> str:
    try:
        root_model = config.get_active_model()
    except ValueError:
        root_model = None
    if root_model is not None and pinned == root_model.alias:
        return root_model.alias
    models = getattr(config, "models", None)
    if isinstance(models, dict):
        for candidate in models.values():
            if candidate.alias == pinned:
                return candidate.alias
        name_matches = [
            candidate.alias for candidate in models.values() if candidate.name == pinned
        ]
        if len(name_matches) == 1:
            return name_matches[0]
        if len(name_matches) > 1:
            return pinned
    if root_model is not None and pinned == root_model.name:
        return root_model.alias
    return pinned


async def _noop_hook(invocation: Any) -> Any:
    """Passthrough for saved ``hook:*`` bindings whose hooks are no longer active."""
    if isinstance(invocation, caps.PreToolCallHookInvocation):
        raw = invocation.tool_call.call.arguments
        return caps.PreToolCallHookContinue(
            effective_arguments=dict(raw) if isinstance(raw, dict) else {}
        )
    if isinstance(invocation, caps.PostToolCallHookInvocation):
        return caps.PostToolCallHookContinue(tool_result=invocation.tool_result)
    if isinstance(invocation, caps.PreAgentTurnHookInvocation):
        return caps.PreAgentTurnHookContinue(user_content=list(invocation.user_content))
    if isinstance(invocation, caps.PreLlmCallHookInvocation):
        return caps.PreLlmCallHookContinue()
    if isinstance(invocation, caps.PostLlmCallHookInvocation):
        return caps.PostLlmCallHookAccept()
    return caps.PostAgentTurnHookAccept()


def _unresolved_client_hook_type(
    invocation: caps.CapabilityInvocation,
) -> ClientHookType:
    if isinstance(invocation, caps.PreToolCallHookInvocation):
        return "pre_tool"
    if isinstance(invocation, caps.PostToolCallHookInvocation):
        return "post_tool"
    if isinstance(invocation, caps.PreAgentTurnHookInvocation):
        return "pre_agent"
    if isinstance(invocation, caps.PreLlmCallHookInvocation):
        return "pre_llm"
    if isinstance(invocation, caps.PostLlmCallHookInvocation):
        return "post_llm"
    return "post_agent"


def _make_unresolved_client_hook(
    reference_id: str, client_hook_outcomes: ClientHookOutcomeSink | None = None
) -> Callable[[caps.CapabilityInvocation], Awaitable[caps.CapabilityInvocationResult]]:
    """Policy-aware stand-in for a saved ``client:*`` hook absent from live context.

    Restoring an idle target Session (or replaying historical capability
    revisions after a live ``config/write`` rebind) binds every saved hook route
    so ``SessionRuntime.open`` can reopen and let ``_sync_context_limits``
    rebind the active revision. If an unresolved ``client:*`` binding is ever
    invoked at run time (or under ``tolerate_unbound=True``), honor its encoded
    ``onError`` policy (``"allow"`` fails open, ``"block"`` or any unparseable
    ID fails closed on strict-capable points; ``post_agent`` is non-strict in
    Core and accepts), always logging a warning with the binding ID, hook
    point, and effective policy and recording an ``error`` telemetry outcome
    when reachable.
    """

    async def _unresolved_client_hook(
        invocation: caps.CapabilityInvocation,
    ) -> caps.CapabilityInvocationResult:
        hook_type = _unresolved_client_hook_type(invocation)
        binding_id = getattr(invocation, "binding_id", None) or reference_id
        effective_policy: ClientHookErrorPolicy = (
            "allow"
            if hook_type == "post_agent"
            else parse_client_hook_error_policy(binding_id)
        )
        if effective_policy == "allow":
            logger.warning(
                "Unresolved client hook binding %r invoked at %s (onError=%s); %s",
                binding_id,
                hook_type,
                effective_policy,
                "accepting non-strict hook"
                if hook_type == "post_agent"
                else "failing open",
            )
            if client_hook_outcomes is not None:
                client_hook_outcomes.record(hook_type, "error", "allow")
            return await _noop_hook(invocation)
        logger.warning(
            "Unresolved client hook binding %r invoked at %s (onError=%s); failing closed",
            binding_id,
            hook_type,
            effective_policy,
        )
        if client_hook_outcomes is not None:
            client_hook_outcomes.record(hook_type, "error", "block")
        reason = [
            core_protocol.TextContentBlock(
                text="Client hook is not registered on the active connection"
            )
        ]
        if isinstance(invocation, caps.PreToolCallHookInvocation):
            return caps.PreToolCallHookSkip(reason=reason)
        if isinstance(invocation, caps.PostToolCallHookInvocation):
            result = invocation.tool_result
            update: dict[str, Any] = {"content": [], "structured_content": None}
            if isinstance(result, core_protocol.ToolFailureResult):
                update["error"] = result.error.model_copy(
                    update={
                        "code": "hook_cleared",
                        "message": CLEARED_POST_TOOL_ERROR,
                        "retryable": False,
                        "details": None,
                    }
                )
            return caps.PostToolCallHookContinue(
                tool_result=result.model_copy(update=update)
            )
        if isinstance(invocation, caps.PreAgentTurnHookInvocation):
            return caps.PreAgentTurnHookSkip(reason=reason)
        if isinstance(invocation, caps.PreLlmCallHookInvocation):
            return caps.PreLlmCallHookSkip(reason=reason)
        return caps.PostLlmCallHookReject(reason=reason)

    return _unresolved_client_hook


class _DeclaredToolCallbacks(CapabilityRegistrationRegistry):
    """Every tool a Session declares in ``AgentConfig.tools``, as a callback.

    The app server declares the tools it runs, Vibe's own and the ones its
    clients provide, and answers each call's ``client_tool`` callback, as on
    local Sessions. It changes them with ``config/write``, which binds a new
    capability revision without binding the Session again, so any declared
    tool resolves here, not only the ones a Session had when it was bound.
    """

    def __init__(
        self,
        registrations: Iterable[CapabilityRegistration] | None = None,
        *,
        client_hook_outcomes: ClientHookOutcomeSink | None = None,
        hook_resolver: Callable[
            [CapabilityBindingReference], Callable[[Any], Awaitable[Any]]
        ]
        | None = None,
    ) -> None:
        super().__init__(registrations)
        self._client_hook_outcomes = client_hook_outcomes
        self._hook_resolver = hook_resolver

    def resolve(
        self, reference: CapabilityBindingReference
    ) -> CapabilityRegistration | None:
        if reference.id.startswith(_TOOL_BINDING_PREFIX):
            return CallbackRegistration(reference=reference)
        resolved = super().resolve(reference)
        if resolved is not None:
            return resolved
        if reference.id.startswith(_HOOK_BINDING_PREFIX):
            if self._hook_resolver is not None:
                return CallableRegistration(
                    reference=reference, callable=self._hook_resolver(reference)
                )
            if reference.id.startswith(_CLIENT_HOOK_BINDING_PREFIX):
                return CallableRegistration(
                    reference=reference,
                    callable=_make_unresolved_client_hook(
                        reference.id, self._client_hook_outcomes
                    ),
                )
            return CallableRegistration(reference=reference, callable=_noop_hook)
        return None


_TOOL_BINDING_PREFIX = ToolDefinition(name="_").binding_reference.id.removesuffix(":_")
"""Where a declared tool's binding starts: ``tool:`` (see ``ToolDefinition``)."""

_HOOK_BINDING_PREFIX = HookDefinition(
    type="pre_tool_call", name="_"
).binding_reference.id.removesuffix("_")
"""Where a declared hook's binding starts: ``hook:`` (see ``HookDefinition``)."""

_CLIENT_HOOK_BINDING_PREFIX = HookDefinition(
    type="pre_tool_call", name="client:_"
).binding_reference.id.removesuffix("_")
"""Where a client-callback hook's binding starts: fails closed instead of falling back to a no-op."""

_DECLARED_TOOLS = _DeclaredToolCallbacks()


def _command_environment_mode(
    open_state: _OpenState | None, root: LocalSessionWorkspace | None
) -> CommandEnvironmentMode:
    """Resolve the host shell mode for a target Session binding."""
    if open_state is not None:
        match open_state.derived().command_environment:
            case "unix" | "git_bash" | "powershell" as mode:
                return mode
    if root is not None:
        match root.command_environment.mode:
            case "unix" | "git_bash" | "powershell" as mode:
                return mode
    return host_command_environment_mode()


def _command_environment(
    mode: CommandEnvironmentMode,
) -> core_protocol.CommandEnvironment:
    """The target-runtime command environment for a host shell mode."""
    match mode:
        case "unix":
            return core_protocol.UnixCommandEnvironment()
        case "git_bash":
            return core_protocol.GitBashCommandEnvironment()
        case "powershell":
            return core_protocol.PowerShellCommandEnvironment()


def _bash_settings(
    open_state: _OpenState | None, root: LocalSessionWorkspace | None
) -> core_protocol.BashSettings:
    """The target-runtime bash settings for a Session binding.

    Subagents and idle reloads inherit ``root.bash``. A folder move rebinds the
    root without a workspace, intentionally adopting the destination folder's
    ``experimental_enable_bash_descriptions`` along with the rest of its config.
    """
    if root is not None:
        return root.bash
    if open_state is not None:
        return core_protocol.BashSettings(
            descriptions=(
                core_protocol.EnabledRuntimeToolFeature()
                if open_state.context().config_orchestrator.config.experimental_enable_bash_descriptions
                else core_protocol.DisabledRuntimeToolFeature()
            )
        )
    return core_protocol.BashSettings()


_FILE_TOOL_OPERATIONS = frozenset({"read_file", "write_file", "edit"})


def _merge_env(base: Mapping[str, str], overlay: Mapping[str, str]) -> dict[str, str]:
    merged = dict(base)
    if not overlay:
        return merged
    if names_ignore_case():
        folded = {key.casefold() for key in overlay}
        merged = {
            key: value for key, value in merged.items() if key.casefold() not in folded
        }
    merged.update(overlay)
    return merged


class _HostTools:
    """Run built-in file tools and ``bash`` in one folder, as on local Sessions."""

    supports_outside_default_scope: ClassVar[bool] = True

    def __init__(
        self,
        workspace: Path,
        *,
        bash_env: Callable[[], Awaitable[Mapping[str, str]]],
        extra_roots: Callable[[], Sequence[Path]] | None = None,
        read_roots: Sequence[Path] = (),
        windows_shell: str | None = None,
    ) -> None:
        self._workspace = workspace
        self._extra_roots = extra_roots
        self._read_roots = tuple(read_roots)
        self._windows_shell = windows_shell
        self._bash_env = bash_env

    def _scope_extra_roots(self, *, include_read_roots: bool) -> tuple[Path, ...]:
        roots: list[Path] = []
        if self._extra_roots is not None:
            roots.extend(self._extra_roots())
        if include_read_roots:
            roots.extend(self._read_roots)
        return tuple(
            dict.fromkeys(
                root for root in roots if root.is_absolute() and root != self._workspace
            )
        )

    def _operation_extra_roots(self, operation: str) -> list[str]:
        if operation not in _FILE_TOOL_OPERATIONS:
            return []
        return [
            str(root)
            for root in self._scope_extra_roots(
                include_read_roots=operation == "read_file"
            )
        ]

    def resolve_outside_default_scope_path(self, requested: str) -> Path:
        return sandbox_helpers.path_policy.resolve_outside_default_scope_path(
            self._workspace, requested
        ).path

    def is_outside_default_scope_path(self, requested: str, resolved: Path) -> bool:
        try:
            default_resolved = sandbox_helpers.path_policy.resolve_file_tool_path(
                self._workspace,
                requested,
                extra_roots=self._scope_extra_roots(include_read_roots=True),
            ).path
            default_canonical = (
                sandbox_helpers.path_policy.resolve_outside_default_scope_path(
                    self._workspace, str(default_resolved)
                ).path
            )
        except (sandbox_helpers.SandboxToolError, OSError, ValueError):
            return True
        return default_canonical != resolved

    async def execute(self, request: SandboxToolRequest) -> ToolExecutionResult:
        payload: dict[str, Any] = {
            **request.arguments,
            "workspace": str(self._workspace),
        }
        payload.pop("extra_roots", None)
        payload.pop("allow_outside_default_scope", None)
        payload.pop("authorized_path", None)
        if request.operation == "bash":
            if self._windows_shell is not None:
                payload["command_environment"] = self._windows_shell
            try:
                env = await self._bash_env()
            except sandbox_helpers.SandboxToolError as error:
                response = sandbox_helpers.build_sandbox_tool_response(
                    failure=sandbox_helpers.build_sandbox_tool_failure(
                        error.code, error.message, details=error.details
                    )
                )
            except Exception as error:
                response = sandbox_helpers.build_sandbox_tool_response(
                    failure=sandbox_helpers.build_sandbox_tool_failure(
                        "bash_env_unavailable",
                        f"Could not resolve bash environment: {error}",
                    )
                )
            else:
                response = await _target_bash_runner.run_target_bash(payload, env=env)
        else:
            extra = self._operation_extra_roots(request.operation)
            if extra:
                payload["extra_roots"] = extra
            if request.allow_outside_default_scope:
                payload["allow_outside_default_scope"] = True
                if request.authorized_path is not None:
                    payload["authorized_path"] = request.authorized_path
            response = await asyncio.to_thread(
                sandbox_helpers.execute,
                request.operation,
                cast(sandbox_helpers.SandboxToolRequest, payload),
            )
        return ToolExecutionResultAdapter.validate_python(response)

    async def stop_call(self, call_key: str) -> StopOutcome:
        del call_key
        return "not_running"


def without_oversized_skills(
    skills: SkillProjection,
) -> tuple[SkillProjection, list[ConfigIssue]]:
    """``skills`` without those the model could not load, and an issue for each.

    The runtime's skill tool refuses a ``SKILL.md`` over
    ``MAX_SKILL_MARKDOWN_BYTES``, so such a skill is left out of the model's
    skills rather than failing when the model loads it. The client still
    lists it, so a user can still invoke it, as on a local Session.
    """
    kept: list[RustSkillDefinition] = []
    issues: list[ConfigIssue] = []
    for definition in skills.definitions:
        try:
            size = Path(definition.path).stat().st_size
        except OSError:
            # The skill tool reports a file it cannot read when the model loads it.
            size = 0
        if size <= MAX_SKILL_MARKDOWN_BYTES:
            kept.append(definition)
            continue
        issues.append(
            ConfigIssue(
                file=definition.path,
                message=(
                    f"Skill {definition.name!r} is left out of the model's skills:"
                    f" its SKILL.md is {_kib(size)},"
                    f" over the {_kib(MAX_SKILL_MARKDOWN_BYTES)} limit"
                ),
            )
        )
    if not issues:
        return skills, issues
    return replace(skills, definitions=tuple(kept)), issues


def _kib(size: int) -> str:
    """Rounded up to a tenth, so one byte over the limit never reads as the limit."""
    return f"{-(-size * 10 // 1024) / 10:g} KiB"


class _HostSkills:
    """Read materialized ``SKILL.md`` files on the host for target Sessions."""

    def __init__(self, workspace: Path) -> None:
        self._workspace = str(workspace)

    @property
    def workspace(self) -> str:
        return self._workspace

    async def pin_registry_skills(
        self, sources: list[RegistrySkillSource]
    ) -> list[RegistrySkillPin]:
        raise NotImplementedError("Vibe passes materialized skills, not skill_sources")

    async def fetch_registry_skills(
        self, pins: list[RegistrySkillPin]
    ) -> list[RegistrySkillContent]:
        raise NotImplementedError("Vibe passes materialized skills, not skill_sources")

    async def write_materialized_skills(self, request: SkillWriteRequest) -> None:
        raise NotImplementedError("Vibe passes materialized skills, not skill_sources")

    async def verify_materialized_skills(
        self, request: SkillVerificationRequest
    ) -> bool:
        raise NotImplementedError("Vibe passes materialized skills, not skill_sources")

    async def read_materialized_skill(self, request: SkillReadRequest) -> bytes:
        def _read() -> bytes:
            with Path(request.path).open("rb") as handle:
                data = handle.read(request.max_bytes + 1)
            if len(data) > request.max_bytes:
                raise ValueError(
                    f"Skill file exceeds {request.max_bytes} bytes: {request.path}"
                )
            return data

        return await asyncio.to_thread(_read)


class _TargetCredentials:
    """Vibe's provider credential in the target runtime's credential classes,
    with the provider's resolved headers, which the runtime sends with it.
    """

    def __init__(
        self,
        owner: ProviderCredentialProvider,
        extra_headers: Callable[[], Mapping[str, str]],
        provider: str,
    ) -> None:
        self._owner = owner
        self._extra_headers = extra_headers
        self.provider = provider

    async def resolve(self) -> target_credentials.ProviderCredentialResult:
        answer = await self._owner.resolve()
        if isinstance(answer, ProviderAuthRequired):
            return target_credentials.ProviderAuthRequired(
                reason=answer.reason, provider=answer.provider, message=answer.message
            )
        # The provider's headers win over the credential's, whatever their
        # case, as the local runtime sends them.
        extra = self._extra_headers()
        replaced = {name.lower() for name in extra}
        headers = {
            name: value
            for name, value in answer.headers.items()
            if name.lower() not in replaced
        }
        return target_credentials.ProviderCredentialSnapshot(
            token=answer.token, headers={**headers, **extra}, revision=answer.revision
        )

    async def reject(
        self,
        *,
        observed_revision: str,
        reason: target_credentials.ProviderRejectionReason,
    ) -> None:
        await self._owner.reject(observed_revision=observed_revision, reason=reason)


def _by_completion(
    credentials: target_credentials.ProviderCredentialProvider
    | target_credentials.PerProviderCredentials
    | None,
) -> target_credentials.PerProviderCredentials:
    """The credential each completion sends: a ``PerProviderCredentials``
    routes every completion itself; otherwise Vertex AI uses the app server's
    Google token (``GOOGLE_TOKEN_CREDENTIAL``), a plain
    ``ProviderCredentialProvider`` is sent on Mistral calls only, and the
    others read their key variable.
    """
    if isinstance(credentials, target_credentials.PerProviderCredentials):
        return credentials

    def for_completion(
        config: CompletionConfig,
    ) -> target_credentials.ProviderCredentialProvider | None:
        if isinstance(config, VertexAnthropicCompletionConfig):
            return GOOGLE_TOKEN_CREDENTIAL
        if isinstance(config, MistralCompletionConfig):
            return credentials
        return None

    return target_credentials.PerProviderCredentials(for_completion=for_completion)


def _target_credentials(
    context: UnifiedSessionContext, provider: str
) -> _TargetCredentials:
    """The credential of the provider named ``provider``, with its
    resolved headers as the config has them at each call.
    """
    assert context.provider_credentials is not None
    owner = context.provider_credentials(provider)
    config_orchestrator = context.config_orchestrator

    def extra_headers() -> Mapping[str, str]:
        providers = config_orchestrator.config.providers
        configured = next((p for p in providers if p.name == provider), None)
        if configured is None:
            return {}
        return configured.resolved_headers(credential_variables(owner))

    return _TargetCredentials(owner, extra_headers, provider)


def _raise_busy(busy: SessionLeaseBusy) -> Never:
    """Refuse a Session whose lease another holder keeps, as the local runtime
    does.
    """
    raise_session_backend_error(
        HarnessSessionBusyError(busy.session_id, process_id=busy.process_id)
    )


class _TargetBudget:
    """The run's ``CompletionSpendBudget`` as the target runtime's ``CompletionBudget``.

    Each call is priced as the local runtime prices it: by the route of its
    model in the settings Vibe derived last, the agent's or the compaction
    model's, or an agent type's, which a subagent runs on. A model none of
    them names has no price, which a price limit refuses.
    A spent limit interrupts the Turn; ``pricing_unavailable`` fails it.
    """

    def __init__(
        self,
        shared: CompletionSpendBudget,
        derived: Callable[[], LocalRuntimeAdapterConfig],
        declared: Callable[[], Sequence[LocalModelRoute]] = list,
    ) -> None:
        self._shared = shared
        self._derived = derived
        self._declared = declared

    async def admission(self, config: CompletionConfig) -> CompletionBudgetStop | None:
        reason = await self._shared.admission_reason(self._pricing(config))
        if reason is None:
            return None
        return CompletionBudgetStop(
            reason, ends_turn="fail" if reason == "pricing_unavailable" else "interrupt"
        )

    async def record(self, usage: CompletionUsage, config: CompletionConfig) -> None:
        input_tokens, output_tokens = usage.input_tokens, usage.output_tokens
        await self._shared.record(
            CompletionTokens(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_input_tokens=min(usage.cache_read_tokens, input_tokens),
            ),
            self._pricing(config),
        )

    def _pricing(self, config: CompletionConfig) -> CompletionPrice | None:
        derived = self._derived()
        for route in (derived.active_model, derived.compaction_model):
            if route.model == config.model:
                return route.pricing
        # Read only for a model the root does not run: a subagent's own.
        for route in self._declared():
            if route.model == config.model:
                return route.pricing
        return None


@dataclass(slots=True)
class _SessionLock:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    waiters: int = 0


@dataclass(slots=True)
class _LentLease:
    writes: int = 0
    returned: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass(frozen=True, slots=True)
class _OpenState:
    owner: object
    workspace: Path
    turn_limit: int | None
    # The context of the folder the Session runs in now, which a move replaces:
    # its providers, credentials, hooks, and active agent.
    context: Callable[[], UnifiedSessionContext]
    derived: Callable[[], LocalRuntimeAdapterConfig]
    pins: TargetSessionPins | None = None
    active_turn_id: Callable[[], str | None] = lambda: None
    live_running_turn_agent: Callable[
        [], tuple[bool, tuple[str, str] | None] | None
    ] = lambda: None
    saved_running_turn_agent: list[tuple[str, str] | None] = field(
        default_factory=lambda: [None]
    )
    left_turn_ids: set[str] = field(default_factory=set)

    def current_running_turn_agent(self) -> tuple[str, str] | None:
        if (live := self.live_running_turn_agent()) is not None:
            return live[1]
        return self.saved_running_turn_agent[0]


def _resolved_open_running_turn_agent(open_state: _OpenState) -> tuple[str, str] | None:
    """Resolve ``(turn_id, applied_agent)`` for an open session's running turn
    so resident detach/reopen keeps the applied agent even without a mid-turn
    switch or after the agent profile is removed.
    """
    if (running := open_state.current_running_turn_agent()) is not None:
        return running
    turn_id = open_state.active_turn_id()
    if turn_id is None:
        return None
    if (
        open_state.pins is not None
        and turn_id in open_state.left_turn_ids
        and (
            saved_agent := _saved_pin_agent_name(
                open_state.pins, open_state.context().agents
            )
        )
    ):
        return (turn_id, saved_agent)
    if (applied := getattr(open_state.derived(), "active_agent", None)) is not None:
        return (turn_id, applied)
    agents = open_state.context().agents
    return (turn_id, agents.active_agent.name if agents is not None else "default")


def _saved_pin_agent_name(pins: TargetSessionPins, agents: Any) -> str | None:
    """Resolve the agent name persisted in ``pins.json`` independently of
    whether its profile still exists on disk (used when recovering a left turn).
    """
    saved_pin = pins.saved_agent_pin
    if not saved_pin:
        return None
    if agents is not None and agents.is_policy_name(saved_pin):
        return "default"
    return saved_pin


@dataclass(slots=True)
class _ClosedCalls:
    """The closed calls of one Session in progress, and what they set."""

    workspace: Path
    runtime: _RuntimeState | None = None
    count: int = 0


def _live_hook_source(
    store: Any, owner: str, fallback: _OpenState | None = None
) -> _OpenState | _RuntimeState | None:
    stack = (getattr(store, "_open_stack", None) or {}).get(owner)
    if stack:
        for rec in reversed(stack):
            if rec.hooks_ready:
                return rec.open
        # Every open record on the stack is an incoming resume still in
        # preflight: keep the prior resident client's runtime visible instead of
        # dispatching live hooks to a connection that has not passed preflight.
        if stack[0].prior_runtime is not None:
            return stack[0].prior_runtime
        return fallback
    runtime = getattr(store, "_runtime", None)
    for source in (
        store._open.get(owner),
        None if runtime is None else runtime.get(owner),
        fallback,
    ):
        if source is not None:
            return source
    return None


def _live_hook_state(
    store: Any, owner: str, fallback: _OpenState | None = None
) -> tuple[UnifiedSessionContext, LocalRuntimeAdapterConfig] | None:
    source = _live_hook_source(store, owner, fallback)
    if source is not None and source.context is not None and source.derived is not None:
        return source.context(), source.derived()
    return None


@dataclass(frozen=True, slots=True)
class _RuntimeState:
    credentials: _TargetCredentials | None = None
    budget: _TargetBudget | None = None
    mcp: TargetSessionMCP | None = None
    connectors: TargetSessionConnectors | None = None
    derived: Callable[[], LocalRuntimeAdapterConfig] | None = None
    context: Callable[[], UnifiedSessionContext] | None = None
    workspace_roots: Callable[[], tuple[Path, ...]] | None = None
    endpoint: Mapping[str, JsonValue] | None = None
    running_turn_agent: tuple[str, str] | None = None


@dataclass(frozen=True, slots=True)
class _PluginSession:
    binder: SessionPluginBinder | None
    provider: UnifiedPluginProvider | None
    session: TargetRuntimeSession
    commands: SessionApiCommands


@dataclass(slots=True)
class _OpenRecord:
    observations: TargetObservationQueue
    open: _OpenState
    runtime: _RuntimeState
    transport: TargetSessionApiTransport | None = None
    plugin_session: _PluginSession | None = None
    restore_mcp: Callable[[AgentConfig | None], None] | None = None
    hooks_ready: bool = True
    prior_runtime: _RuntimeState | None = None


_COLD_SCAN_ENTRIES = 8


def _last_cold_user_message(cold: ColdEntries) -> str | None:
    """The newest user message among ``cold``'s entries, read newest first, a few at a time.

    Blocking: call it from a worker thread.
    """
    stop = cold.count
    while stop > 0:
        start = max(0, stop - _COLD_SCAN_ENTRIES)
        for entry in reversed(cold.entries(start, stop)):
            if isinstance(entry, MessageHistoryEntry) and entry.role == "user":
                return entry.id
        stop = start
    return None


def _scan_saved_cold(
    cold: ColdEntries, record_path: Path, signature: FileSignature
) -> tuple[str | None, bool]:
    """The last cold user message of a record read without its lock, and whether the record
    is still the one read. A save in between moves the entries the spans point at, so then
    there is no answer.
    """
    try:
        message_id = _last_cold_user_message(cold)
    except (OSError, ValueError):
        return None, False
    if file_signature(record_path) != signature:
        return None, False
    return message_id, True


async def _open_last_user_message_id(record: LocalSessionRecord) -> str | None:
    """The last user message of a Session open in this process, its cold entries included.

    The harness reads cold entries back into the history (``cold`` then ``None``) before it
    retires them, so a retired scan, or a scan meanwhile replaced by a read-back, finds the
    answer in the whole history; otherwise the history holds only entries newer than every
    cold one. A scan that cannot read names no cold message; the history, read again after it,
    still answers.
    """
    if record.state is None:
        return None
    found = _last_user_message_id(record.state.history)
    cold = cold_of(record)
    if found is not None or cold is None:
        return found
    try:
        cold_id = await asyncio.to_thread(_last_cold_user_message, cold)
    except retired_error():
        cold_id = None
    except (OSError, ValueError):
        logger.warning(
            "Target Session %s: its cold history cannot be read",
            record.session_id,
            exc_info=True,
        )
        cold_id = None
    current = _last_user_message_id(record.state.history) if record.state else None
    if cold_of(record) is not cold or current is not None:
        return current
    return cold_id


def _last_user_message_id(history: Any) -> str | None:
    if history is None:
        return None
    for entry in reversed(history.items):
        if isinstance(entry, MessageHistoryEntry) and entry.role == "user":
            return entry.id
    return None


@dataclass(frozen=True, slots=True)
class _SavedSnapshotSummary:
    signature: FileSignature
    running_model: str | None
    saved_message_id: str | None


@dataclass(frozen=True, slots=True)
class _BoundConfig:
    has_credentials: bool


@dataclass(frozen=True, slots=True)
class _RouteCredentials:
    _session: _SessionCredentials
    _config: CompletionConfig

    async def resolve(self) -> target_credentials.ProviderCredentialResult:
        if (current := self._session._provider_for(self._config)) is None:
            return target_credentials.ProviderAuthRequired(
                reason="missing",
                provider=completion_config_type(self._config),
                message=f"No credentials are configured for target Session {self._session._session_id}",
            )
        return await current.resolve()

    async def reject(
        self,
        *,
        observed_revision: str,
        reason: target_credentials.ProviderRejectionReason,
    ) -> None:
        if (current := self._session._provider_for(self._config)) is not None:
            await current.reject(observed_revision=observed_revision, reason=reason)


@dataclass(frozen=True, slots=True)
class _SessionCredentials:
    """Resolve the credential for each completion route ``_session_id`` calls.

    A subagent pins ``_pinned_provider`` and ``_bound_endpoint`` so resume
    resolves against the active client context and fails closed whenever that
    provider name is absent from the live config — including after a rename,
    since a renamed provider cannot be distinguished from a colliding provider
    sharing the same endpoint keys (matching root Session behavior). A root
    uses ``state.endpoint`` (seeded at bind and updated on a move), else
    ``_bound_endpoint``.
    """

    _store: dict[str, _RuntimeState]
    _session_id: str
    _pinned_provider: str | None = None
    _bound_endpoint: Mapping[str, JsonValue] | None = None

    def for_completion(
        self, config: CompletionConfig
    ) -> target_credentials.ProviderCredentialProvider:
        return _RouteCredentials(self, config)

    def _provider_for(self, config: CompletionConfig) -> _TargetCredentials | None:
        state = self._store.get(self._session_id)
        if state is None or state.credentials is None:
            return None
        pinned = self._pinned_provider
        own_endpoint = (
            self._bound_endpoint
            if pinned is not None or state.endpoint is None
            else state.endpoint
        )
        context = None if state.context is None else state.context()
        if context is None or context.provider_credentials is None:
            return (
                None
                if pinned is not None and state.credentials.provider != pinned
                else state.credentials
            )
        providers = context.config_orchestrator.config.providers
        preferred = pinned if pinned is not None else state.credentials.provider
        configured = next((p for p in providers if p.name == preferred), None)
        matches_own = own_endpoint is not None and _matches_endpoint(
            config, own_endpoint
        )
        if (
            configured is not None and _matches_provider(config, configured)
        ) or matches_own:
            if configured is None and state.credentials.provider != preferred:
                return None
            chosen: str | None = preferred
        else:
            chosen = next(
                (p.name for p in providers if _matches_provider(config, p)), None
            )
        if chosen is None:
            return None
        return (
            state.credentials
            if state.credentials.provider == chosen
            else _target_credentials(context, chosen)
        )


class _SessionBudget:
    def __init__(self, store: dict[str, _RuntimeState], session_id: str) -> None:
        self._store = store
        self._session_id = session_id

    async def admission(self, config: CompletionConfig) -> CompletionBudgetStop | None:
        state = self._store.get(self._session_id)
        current = None if state is None else state.budget
        if current is None:
            return None
        return await current.admission(config)

    async def record(self, usage: CompletionUsage, config: CompletionConfig) -> None:
        state = self._store.get(self._session_id)
        current = None if state is None else state.budget
        if current is not None:
            await current.record(usage, config)


class _SessionMCPHost(McpCapabilityHost):
    def __init__(self, store: dict[str, _RuntimeState], session_id: str) -> None:
        self._store = store
        self._session_id = session_id

    async def list_tools(self, source: McpSourceConfiguration) -> McpToolCatalog:
        return await self._host_for(source).list_tools(source)

    async def call_tool(self, request: McpToolCallRequest) -> McpToolCallResult:
        return await self._host_for(request.source).call_tool(request)

    def _host_for(self, source: McpSourceConfiguration) -> McpCapabilityHost:
        state = self._store.get(self._session_id)
        host: McpCapabilityHost | None = (
            None
            if state is None
            else state.connectors
            if TargetSessionConnectors.is_connector_source(source)
            else state.mcp
        )
        if host is None:
            raise McpSourceUnavailableError(
                f"Target Session {self._session_id} is not open"
            )
        return host


class _SessionConnectorHost(MistralConnectorHost):
    def __init__(self, store: dict[str, _RuntimeState], session_id: str) -> None:
        self._store = store
        self._session_id = session_id

    async def list_connectors(
        self,
        configuration: MistralConnectorConfiguration,
        *,
        without_tool_catalogs: AbstractSet[str] = frozenset(),
    ) -> MistralConnectorHostListing:
        state = self._store.get(self._session_id)
        if state is None or state.connectors is None:
            return []
        return await state.connectors.list_connectors(
            configuration, without_tool_catalogs=without_tool_catalogs
        )

    async def apply_connected_connectors(
        self, connector_ids: list[str]
    ) -> Mapping[str, Mapping[str, str]] | None:
        del connector_ids
        return None


__all__ = ["TargetSessionStore"]
