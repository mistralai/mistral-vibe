"""The ``RuntimeSessionPort`` of a target runtime Session.

Turns, approvals, reads and events use the Session API path. This class serves
the rest: identity, active Turn, context between Turns, pins, MCP, connectors,
empty answers for plugins, and refusals for everything else. There is no
prompt queue: a prompt is started if the Session is idle and refused otherwise.
"""

from __future__ import annotations

import asyncio
from collections.abc import (
    Awaitable,
    Callable,
    Iterable,
    Mapping,
    Sequence,
    Set as AbstractSet,
)
from contextlib import AbstractAsyncContextManager, nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Never
from uuid import uuid4

from mistralai.vibe.harness.app_server.session.transport import SessionTurnActiveError

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    ContentBlockAdapter,
    HistoryEntry,
    InputContextMessageHistoryEntry,
    PageRequest,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    ContextMessage,
    SessionHistoryListParams,
    SessionHistoryListResponse,
    SessionReadParams as ApiSessionReadParams,
    SessionTurnsListParams,
    SessionTurnsListResponse,
    TurnStartParams as ApiTurnStartParams,
    TurnSteerParams as ApiTurnSteerParams,
    TurnSteerResponse as ApiTurnSteerResponse,
)
from mistralai_vibe_local_harness.session_protocol import (
    TURN_QUEUE_MAX_ITEMS,
    PluginInfo,
    SessionReadResult,
    SessionSnapshot,
    TurnEnqueueResponse,
    TurnQueue,
    TurnQueueReadResponse,
)
from mistralai_vibe_local_harness.vibe import (
    HarnessConfigurationRejectedError,
    HarnessSessionError,
    HarnessTurnConflictError,
    MCPRouteSnapshot,
    SessionWorkspace,
)
from mistralai_vibe_local_harness.vibe._mcp_apps import MCPAppToolDenied
from mistralai_vibe_local_harness.vibe._mcp_models import MCPRuntimeFailure
from mistralai_vibe_local_harness.vibe._projection import first_user_message_preview
from mistralai_vibe_local_harness.vibe._storage import PluginLockV1, SessionPin
from vibe.app_server._message_source import is_user_message
from vibe.app_server._runtime_host_port import LocalOnlyOperation, target_unsupported
from vibe.app_server._session_api_commands import api_blocks, refuse_images_not_inline
from vibe.app_server._session_api_projection import ApiHistoryProjection
from vibe.app_server._session_api_session import ApiSessionState
from vibe.app_server._session_commands import CommandResult
from vibe.app_server._session_message import SessionMessageInjectParams
from vibe.app_server._session_projection import display_roots_for
from vibe.app_server._target_display_content import (
    hidden_target_context_message,
    with_block_meta,
    with_display_content,
)
from vibe.app_server._target_hooks import (
    TargetHookEnv,
    gate_target_mcp_app_tool_call,
    target_hook_definitions,
)
from vibe.app_server._target_images import inline_image_files
from vibe.app_server._target_session_errors import session_refusals
from vibe.app_server._time import now_ms
from vibe.app_server.models import PublicEntryGenerationStatus, PublicMessageEntry
from vibe.app_server.protocol import ContextInjectParams, ProtocolErrorCode
from vibe.observability.logging import logger
from vibe.user_content import UserDisplayContent

if TYPE_CHECKING:
    from mistralai.vibe.harness.app_server.session import (
        MistralConnectorConfiguration as AgentConnectorConfig,
    )

    from mistralai_vibe_local_harness.protocol import RustHarnessConfig
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        McpSourceConfiguration as ApiMcpSource,
        NoticeEvent,
    )
    from mistralai_vibe_local_harness.session_protocol import (
        HostEffectRecord,
        JsonObject,
        SessionReadParams,
        TurnEnqueueParams,
    )
    from mistralai_vibe_local_harness.vibe import (
        HarnessSessionSubscription,
        LocalRuntimeAdapterConfig,
        ResolvedMCPCatalog,
        SessionConfig,
    )
    from mistralai_vibe_local_harness.vibe._mcp_models import (
        MCPCallAdmit,
        MCPNormalizedResult,
        MCPReadAdmit,
        MCPToolDescriptor,
    )
    from vibe.app_server import _session_backend_port as port
    from vibe.app_server._session_backend_port import (
        ResolvedConnectorCatalog,
        ResolvedConnectorSelection,
    )
    from vibe.app_server._session_data_store import SessionDataStore
    from vibe.app_server._target_connectors import (
        TargetConnectorRouteSnapshot,
        TargetSessionConnectors,
    )
    from vibe.app_server._target_mcp import TargetSessionMCP
    from vibe.app_server._target_observations import TargetObservationQueue
    from vibe.app_server._target_session_pins import TargetSessionPins
    from vibe.app_server._target_session_transport import TargetSessionApiTransport
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedRuntimeDerivation,
        UnifiedSessionContext,
    )

_MOVING: LocalOnlyOperation = "Moving a Session to another folder"
_EMPTY_QUEUE = TurnQueue(items=[], paused=False, max_items=TURN_QUEUE_MAX_ITEMS)
_FIRST_TURN_ENTRIES = 8


type _CapabilityDirtyAttr = Literal["_mcps_dirty", "_connectors_dirty", "_hooks_dirty"]


class TargetRuntimeSession:  # noqa: PLR0904 - implements RuntimeSessionPort
    """One root Session of the target runtime."""

    def __init__(  # noqa: PLR0913, PLR0915 - one collaborator per concern, all keyword-only
        self,
        transport: TargetSessionApiTransport,
        *,
        cwd: str,
        ephemeral: bool,
        started_by_session_id: str | None,
        ended_left_turn: bool,
        on_shutdown: Callable[[], None],
        derived: SessionConfig,
        provider: str | None,
        observations: TargetObservationQueue,
        pins: TargetSessionPins,
        mcp: TargetSessionMCP,
        connectors: TargetSessionConnectors,
        on_release_plugins: Callable[[], Awaitable[None]] | None = None,
        attachments_root: Path | None = None,
        workspace_roots: tuple[Path, ...] = (),
        hook_env: Callable[[], TargetHookEnv | None] | None = None,
        saved_core_mcps: Iterable[str] | None = None,
        data_store: SessionDataStore | None = None,
        running_turn_agent: tuple[str, str] | None = None,
    ) -> None:
        self._transport = transport
        self._attachments_root = attachments_root
        self._hook_env = hook_env
        self._widened_roots: tuple[Path, ...] = ()
        self.mcp = mcp
        self.connectors = connectors
        if connectors is not None:
            connectors.on_quarantine = lambda: self._mark_dirty("_connectors_dirty")
        self._on_release_plugins = on_release_plugins
        self._observations = observations
        self._pins = pins
        self._data_store = data_store
        self._running_turn_agent = running_turn_agent
        self._core_mcp_servers: set[str] = set()
        self._pending_http_relist: set[str] = set()
        self._synced_http_fingerprints: dict[str, tuple[object, ...]] = {}
        self._http_relist_epoch = 0
        if saved_core_mcps:
            self.note_core_mcps(saved_core_mcps)
        self._derived = derived
        self._context: UnifiedSessionContext | None = None
        self.provider = provider
        """The provider the Session runs on; ``None`` until it starts."""
        self.check_by_writing: Callable[[SessionConfig], Awaitable[None]] | None = None
        """Writes a configuration's model, which the target refuses when the
        context does not fit it; set by the store once its commands exist."""
        self.move_provider: Callable[[str], Awaitable[None]] | None = None
        """Switches the Session's credential to a provider, then saves that
        provider as the one it runs on; set by the store that holds it."""
        self.write_mcps: (
            Callable[[Mapping[str, ApiMcpSource]], Awaitable[None]] | None
        ) = None
        self.relist_mcps: (
            Callable[[AbstractSet[str]], Awaitable[bool | None]] | None
        ) = None
        self._mcps_dirty = False
        self._mcp_pins_dirty = False
        self.write_connectors: (
            Callable[[AgentConnectorConfig | None], Awaitable[None]] | None
        ) = None
        self._connectors_dirty = False
        self.write_hooks: Callable[[Sequence[Any]], Awaitable[None]] | None = None
        self._hooks_dirty = False
        self._sync_locks: dict[_CapabilityDirtyAttr, asyncio.Lock] = {
            "_mcps_dirty": asyncio.Lock(),
            "_connectors_dirty": asyncio.Lock(),
            "_hooks_dirty": asyncio.Lock(),
        }
        self._sync_revisions: dict[_CapabilityDirtyAttr, int] = {
            "_mcps_dirty": 0,
            "_connectors_dirty": 0,
            "_hooks_dirty": 0,
        }
        self.keep_host_effect: Callable[[JsonObject], Awaitable[None]] | None = None
        """Keeps a transcript row the app server authored, a public entry, and
        shows it; set by the adapter that hosts this Session."""
        self.publish_host_notice: Callable[[str, str, str | None], None] | None = None
        """Sends a notice (message, level, code) to the clients as a ``warning``;
        set by the adapter that hosts this Session."""
        self.reopen_notices: tuple[NoticeEvent, ...] = ()
        self._on_shutdown = on_shutdown
        self._workspace = SessionWorkspace(
            cwd=Path(cwd), roots=(Path(cwd), *workspace_roots)
        )
        self._start_folder: tuple[Path, str] | None = None
        self._start_waits_for: Callable[[], Awaitable[object]] | None = None
        self._ephemeral = ephemeral
        self._started_by_session_id = started_by_session_id
        self._ended_left_turn = ended_left_turn
        self._shutdown_done = False
        self._plugin_lock: PluginLockV1 = PluginLockV1(plugins=[])
        self.read_plugin_info_fn: Callable[[], Awaitable[PluginInfo]] | None = None

    # Reads and Turn state

    @property
    def session_id(self) -> str:
        return self._transport.session_id

    @property
    def parent_session_id(self) -> str | None:
        return None

    @property
    def observations(self) -> TargetObservationQueue:
        """The model and tool facts of this Session and its subagents, to drain."""
        return self._observations

    @property
    def ended_left_turn(self) -> bool:
        """Whether reopening it ended, as interrupted, a Turn left running."""
        return self._ended_left_turn

    @property
    def started_by_session_id(self) -> str | None:
        return self._started_by_session_id

    @property
    def ephemeral(self) -> bool:
        """Whether Vibe's own files are unsaved.

        They are saved at the first Turn, or at the first context sent between
        Turns, which starts the Session in the target runtime too.
        """
        return self._ephemeral and not self._transport.turned

    @property
    def active_turn_id(self) -> str | None:
        return self._transport.active_turn_id

    @property
    def turn_waits(self) -> bool:
        return self.active_turn_id is not None

    @property
    def has_turn_work(self) -> bool:
        return self.active_turn_id is not None

    @property
    def has_active_work(self) -> bool:
        return self.active_turn_id is not None or self._transport.processes_run

    @property
    def has_subagent_turn_work(self) -> bool:
        """Whether a subagent the app server follows runs a Turn: the tree
        still works while the root waits, so it is not released.
        """
        return self._transport.subagent_turns_run

    async def read(self, params: SessionReadParams) -> SessionReadResult:
        """The Session as the local runtime would report it."""
        return SessionReadResult(
            snapshot=await read_snapshot(
                self._transport,
                self.session_id,
                self._workspace.cwd,
                params.history_limit,
                display_roots=display_roots_for(
                    str(self._workspace.cwd),
                    (self._workspace.cwd, *self._workspace.roots),
                ),
            )
        )

    async def first_prompt_preview(self) -> str | None:
        return await read_first_prompt_preview(
            self._transport, self.session_id, self._workspace.cwd
        )

    async def subscribe(self, params: SessionReadParams) -> HarnessSessionSubscription:
        target_unsupported("Following a Session outside the Session API")

    def observe_events(
        self,
        observer_id: str,
        observer: Callable[[JsonObject], None],
        *,
        places_notices: bool = True,
    ) -> SessionSnapshot:
        target_unsupported("Observing raw runtime events")

    def stop_observing_events(self, observer_id: str) -> None:
        return None

    def guard_request(self) -> None:
        return None

    def turn_admission_boundary(self) -> AbstractAsyncContextManager[None]:
        return nullcontext()

    def turn_start_boundary(self) -> AbstractAsyncContextManager[None]:
        return nullcontext()

    async def wait_for_recovered_turn(self) -> None:
        await self._transport.wait_for_active_turn()

    async def wait_for_reserved_turn(self) -> None:
        return None

    def configure_turn_settlement(self, settle: Callable[[], Awaitable[None]]) -> None:
        return None

    def configure_waiting_turn_steer(self, steered: Callable[[], None]) -> None:
        return None

    def configure_model_wait_wake_source(self, source: Callable[[], bool]) -> None:
        # The target runtime still holds every wait to its deadline, so it needs
        # no wake source yet: a gap in section 5.4 of the migration plan
        # (agents/harness/harness/docs/vibe-cli-app-server-migration.md).
        return None

    async def start_turn(
        self, params: object, *, content_meta: JsonObject | None = None
    ) -> Never:
        target_unsupported("A Turn with Vibe display content")

    async def start_scheduled_turn(
        self, params: object, loop_id: str, *, content_meta: JsonObject | None = None
    ) -> Never:
        target_unsupported("Scheduled prompts")

    async def steer_turn(
        self, params: object, *, content_meta: JsonObject | None = None
    ) -> Never:
        target_unsupported("Steering with Vibe display content")

    async def interrupt_turn(self, params: object) -> Never:
        target_unsupported("Interrupting outside the Session API")

    async def respond_to_callback(self, params: object) -> Never:
        target_unsupported("Answering a callback outside the Session API")

    async def compact(self, params: object) -> Never:
        target_unsupported("Compaction outside the Session API")

    async def shutdown(self) -> None:
        if self._shutdown_done:
            return
        self._shutdown_done = True
        try:
            await self._transport.close()
        finally:
            self._on_shutdown()
            try:
                await self.mcp.aclose()
            finally:
                try:
                    await self.connectors.aclose()
                finally:
                    if self._on_release_plugins is not None:
                        await self._on_release_plugins()

    # Prompt queue

    @property
    def turn_queue(self) -> TurnQueue:
        return _EMPTY_QUEUE

    async def enqueue_turn(
        self, params: TurnEnqueueParams
    ) -> CommandResult[TurnEnqueueResponse]:
        """Start the prompt if the Session is idle; refuse it otherwise.

        The queue item ID is the prompt's entry ID.
        """
        if not params.entries or params.entries[-1].role != "user":
            target_unsupported("Queueing context entries")
        context_messages: list[ContextMessage] = []
        for context_entry in params.entries[:-1]:
            msg = hidden_target_context_message(context_entry)
            if msg is None:
                target_unsupported("Queueing context entries")
            refuse_images_not_inline(msg.content)
            context_messages.append(msg)
        entry = params.entries[-1]
        display = entry.annotations.vibe_user_display_content
        blocks = [
            ContentBlockAdapter.validate_python(
                block.model_dump(mode="json", by_alias=True)
            )
            for block in entry.content
        ]
        blocks = await inline_image_files(blocks, self.image_source_roots)
        message = with_display_content(
            blocks,
            None
            if display is None
            else UserDisplayContent.model_validate(display.model_dump()),
        )
        entry_id = entry.entry_id or str(uuid4())
        await self.push_mcp_capabilities()
        await self.push_connector_capabilities()
        await self.push_hook_capabilities()
        try:
            with session_refusals(self.session_id):
                await self._transport.start_queued_turn(
                    ApiTurnStartParams(
                        idempotency_key=params.idempotency_key,
                        session_id=self.session_id,
                        message_entry_id=entry_id,
                        message=message,
                        context_messages=context_messages,
                    ),
                    entry_id=entry_id,
                )
        except SessionTurnActiveError as exc:
            target_unsupported(
                "Queueing a prompt while a Turn runs",
                code=ProtocolErrorCode.CONFLICT,
                activeTurnId=exc.active_turn_id,
            )
        return CommandResult(response=TurnEnqueueResponse(queue_item_id=entry_id))

    async def read_turn_queue(
        self, params: object
    ) -> CommandResult[TurnQueueReadResponse]:
        return CommandResult(response=TurnQueueReadResponse(queue=_EMPTY_QUEUE))

    async def remove_queued_turn(self, params: object) -> Never:
        target_unsupported("Editing the prompt queue")

    async def replace_queued_turn(self, params: object) -> Never:
        target_unsupported("Editing the prompt queue")

    async def resume_turn_queue(self, params: object) -> Never:
        target_unsupported("Resuming the prompt queue")

    async def start_queued_turn_edit(self, params: object) -> Never:
        target_unsupported("Editing the prompt queue")

    async def save_queued_turn_edit(self, params: object) -> Never:
        target_unsupported("Editing the prompt queue")

    async def cancel_queued_turn_edit(self, params: object) -> Never:
        target_unsupported("Editing the prompt queue")

    async def abandon_queued_turn_edit(self, params: object) -> Never:
        target_unsupported("Editing the prompt queue")

    async def abandon_active_queued_turn_edit(self) -> None:
        return None

    # Workspace, fork and pins

    @property
    def cwd(self) -> str:
        return str(self._workspace.cwd)

    @property
    def workspace(self) -> SessionWorkspace:
        return self._workspace

    @property
    def next_workspace(self) -> SessionWorkspace:
        return self._workspace

    @property
    def started(self) -> bool:
        """Whether the Session exists in the runtime; it starts at its first command."""
        return self._transport.started

    @property
    def context(self) -> UnifiedSessionContext:
        """The context of its folder, whose configuration it starts with; the
        store sets it when it opens the Session, and a move replaces it.
        """
        if self._context is None:
            raise RuntimeError(
                f"No context was set for target Session {self.session_id!r}"
            )
        return self._context

    @context.setter
    def context(self, context: UnifiedSessionContext) -> None:
        self._context = context

    def moved_to(
        self,
        cwd: str,
        context: UnifiedSessionContext,
        derivation: UnifiedRuntimeDerivation,
    ) -> None:
        """Record a move to ``cwd``, with the ``context`` and ``derivation`` built there.

        A started Session moved in the runtime first; one not started yet starts
        where it opened, from them, and moves here at its first message
        (``TargetSessionStore._start``).
        """
        self._workspace = SessionWorkspace(
            cwd=Path(cwd), roots=(Path(cwd), *derivation.adapter_config.workspace.roots)
        )
        self._widened_roots = ()
        self._context = context
        self._derived = derivation.session_config

    def entered(
        self, workspace: SessionWorkspace, *, keep_widened: Callable[[Path], bool]
    ) -> Callable[[], None]:
        """Record that the runtime moved it into ``workspace`` during a Turn,
        as ``enter_worktree`` moves it: the context and configuration it was
        derived with stay, as on a local Session. Its roots become
        ``workspace``'s, and it keeps the widened folders ``keep_widened``
        keeps, so the checkout it left is no root anymore, as on a local
        Session. Returns what undoes it.
        """
        before = (self._workspace, self._widened_roots)
        kept = tuple(root for root in self._widened_roots if keep_widened(root))
        self._workspace = SessionWorkspace(
            cwd=workspace.cwd,
            roots=(*workspace.roots, *kept),
            path_space=workspace.path_space,
        )
        self._widened_roots = kept

        def undo() -> None:
            self._workspace, self._widened_roots = before

        return undo

    def start_in(
        self,
        cwd: str,
        context: UnifiedSessionContext,
        derivation: UnifiedRuntimeDerivation,
    ) -> Callable[[], None]:
        """Start in ``cwd``, with the ``context`` and ``derivation`` built there,
        as if it had opened there: no move is recorded.

        For a Session started in a new worktree, which the app server makes
        after the open, as a local Session moves into it then; its start waits
        for it (``start_after``). Only before the Session starts in the runtime.
        Returns what undoes it, for a move that fails after it: the worktree is
        then deleted, and the Session starts where it opened.
        """
        if self.started:
            raise RuntimeError(
                f"Target Session {self.session_id!r} has started: move it instead"
            )
        before = (
            self._workspace,
            self._widened_roots,
            self._context,
            self._derived,
            self._start_folder,
        )
        self.moved_to(cwd, context, derivation)
        self._start_folder = (Path(cwd), derivation.core_config.system_instructions)

        def undo() -> None:
            (
                self._workspace,
                self._widened_roots,
                self._context,
                self._derived,
                self._start_folder,
            ) = before

        return undo

    def start_after(self, gate: Callable[[], Awaitable[object]]) -> None:
        """Hold its start in the runtime, whichever command sends it, until
        ``gate`` returns: the folder it starts in is decided then.
        """
        self._start_waits_for = gate

    async def wait_to_start(self) -> None:
        """Wait for what ``start_after`` named, if anything: the store's start
        calls it first.
        """
        if self._start_waits_for is not None:
            await self._start_waits_for()

    @property
    def start_folder(self) -> tuple[Path, str] | None:
        """The folder ``start_in`` named and its instructions, which the start
        takes instead of the folder it opened in; ``None`` without one.
        """
        return self._start_folder

    def move_workspace(
        self,
        workspace: SessionWorkspace,
        *,
        on_moved: Callable[[SessionWorkspace], Awaitable[None]] | None = None,
        on_dropped: Callable[[], Awaitable[None]] | None = None,
        keep_widened: Callable[[Path], bool] | None = None,
    ) -> Never:
        target_unsupported(_MOVING)

    async def drop_workspace_move(self) -> None:
        return None

    async def widen_workspace(self, roots: tuple[Path, ...]) -> bool:
        if not roots:
            return False
        canonical = SessionWorkspace(
            cwd=self._workspace.cwd, roots=roots, path_space=self._workspace.path_space
        ).roots
        added = tuple(r for r in canonical if r not in self._workspace.roots)
        if not added:
            return False
        self._widened_roots = tuple(dict.fromkeys((*self._widened_roots, *added)))
        self._workspace = SessionWorkspace(
            cwd=self._workspace.cwd,
            roots=(*self._workspace.roots, *added),
            path_space=self._workspace.path_space,
        )
        return True

    @property
    def image_source_roots(self) -> tuple[Path, ...]:
        """Where an image file may be read from: the workspace roots and the
        Session's attachments folder.
        """
        attachments = (
            () if self._attachments_root is None else (self._attachments_root,)
        )
        return (*self._workspace.roots, *attachments)

    @property
    def widened_roots(self) -> tuple[Path, ...]:
        return tuple(r for r in self._widened_roots if r in self._workspace.roots)

    def pin(self, pin: SessionPin) -> str | None:
        return self._pins.get(pin)

    async def persist_pin(self, pin: SessionPin, value: str) -> bool:
        return await self._pins.persist(pin, value)

    @property
    def instructions_agent(self) -> str | None:
        """The agent the Session's instructions were built for, saved while it
        runs another one, whose instructions it holds under a key
        (``SessionApiCommands.write_agent_instructions``); None otherwise.
        """
        return self._pins.instructions_agent

    async def persist_instructions_agent(self, agent: str | None) -> None:
        await self._pins.persist_instructions_agent(agent)

    @property
    def running_turn_agent(self) -> tuple[str, str] | None:
        return self._running_turn_agent

    async def clear_running_turn_agent(self) -> None:
        self._running_turn_agent = None
        if self._data_store is not None:
            await self._data_store.persist_running_turn_agent(None)

    async def persist_dropped_mcp_namespaces_before_start(
        self, started_mcps: Mapping[str, object]
    ) -> None:
        """Persist pinned MCP namespaces omitted from the initial target config.

        If an MCP App ran before the first Turn and its server was later
        disabled before start, Harness ``current.mcps`` will not carry its
        namespace; writing ``target/pins.json`` before ``session/start`` ensures
        an unwritable pins file aborts start rather than losing the pin.
        """
        assigned = self.mcp.assigned_namespaces()
        if not (assigned.keys() <= started_mcps.keys()):
            await self._pins.persist_mcp_namespaces(assigned)

    async def save_pins(self, started_on: SessionConfig) -> None:
        """Save the pins picked before the Session started, and each later one.

        The model pin names the model it started on, whatever started it: a
        Turn, a ``!`` command or added context.
        """
        await self.pin_model(started_on)
        await self._pins.save_started(mcp_namespaces=self.mcp.assigned_namespaces())

    async def pin_model(self, config: SessionConfig) -> None:
        """Pin the model ``config`` runs, which the Session runs from now on.

        A started target Session keeps the model it runs across a reopen, so a
        reopen derives that model, not the current default, which the next
        model write would otherwise send to it.
        """
        alias = config.local.active_model_alias
        if alias is not None:
            await self._pins.persist(SessionPin.ACTIVE_MODEL, alias)

    async def promote(self) -> bool:
        if not self.ephemeral:
            return False
        await self._transport.ensure_started()
        if not self.ephemeral:
            return False
        self._ephemeral = False
        return True

    @property
    def mcp_discovery_due(self) -> bool:
        return self.mcp.discovery_due

    @property
    def mcp_servers_failing(self) -> frozenset[str]:
        return self.mcp.failing_servers

    async def _reconcile_mcp_namespaces(self, *, sync: bool = False) -> bool:
        if self.mcp.namespaces_verified:
            return True
        if self._pins.mcp_namespaces_unreadable:
            try:
                await self._pins.recover_mcp_namespaces()
            except OSError:
                return False
        if self._pins.mcp_namespaces_unreadable:
            return False
        self.mcp.restore_namespaces(
            saved_pins=self._pins.mcp_namespaces, saved_mcps={}, unreadable=False
        )
        if sync:
            try:
                await self._sync_mcps()
            except OSError:
                self._mark_dirty("_mcps_dirty")
        return True

    async def read_mcp(self) -> MCPRouteSnapshot:
        if not self.mcp.namespaces_verified:
            await self._reconcile_mcp_namespaces(sync=True)
        return await self.mcp.read()

    async def _persist_mcp_namespaces_now(self) -> None:
        """Persist verified MCP namespaces on started Sessions without touching Core."""
        if not self._transport.started or not self.mcp.namespaces_verified:
            return
        namespaces = self.mcp.assigned_namespaces()
        try:
            await self._pins.persist_mcp_namespaces(namespaces)
        except OSError:
            self._mcp_pins_dirty = True
            logger.warning(
                "Could not persist MCP namespaces for target Session %s; "
                "will retry on next sync",
                self.session_id,
                exc_info=True,
            )
            return
        if self.mcp.assigned_namespaces() == namespaces:
            self._mcp_pins_dirty = False

    def _http_relist_fingerprints(self) -> Mapping[str, tuple[object, ...]]:
        if hasattr(self.mcp, "http_relist_fingerprints"):
            return self.mcp.http_relist_fingerprints()
        return {}

    def _queue_http_relist(self, names: Iterable[str]) -> None:
        if added := set(names):
            self._pending_http_relist.update(added)
            self._http_relist_epoch += 1

    def _queue_changed_http_relists(
        self, before: Mapping[str, tuple[object, ...]], *, force: bool = False
    ) -> None:
        after = self._http_relist_fingerprints()
        if force:
            self._queue_http_relist(after)
            return
        self._queue_http_relist(
            name
            for name, fp in after.items()
            if (name in before and before[name] != fp)
            or (
                name in self._synced_http_fingerprints
                and self._synced_http_fingerprints[name] != fp
            )
        )

    async def reconfigure_mcp(
        self,
        configuration: ResolvedMCPCatalog,
        *,
        force_remote_discovery: bool,
        push_to_core: bool = True,
        cached_only: bool = False,
        port_catalog: port.ResolvedMCPCatalog | None = None,
    ) -> MCPRouteSnapshot:
        before_fps = self._http_relist_fingerprints()
        await self._reconcile_mcp_namespaces()
        snapshot = await self.mcp.reconfigure(
            configuration,
            force_remote_discovery=force_remote_discovery,
            cached_only=cached_only,
            port_catalog=port_catalog,
        )
        self._queue_changed_http_relists(before_fps, force=force_remote_discovery)
        if push_to_core:
            await self._sync_mcps()
        else:
            await self._persist_mcp_namespaces_now()
            self._mark_dirty("_mcps_dirty")
        return snapshot

    async def discover_pending_mcp(self, *, refresh: bool = True) -> MCPRouteSnapshot:
        before_fps = self._http_relist_fingerprints()
        await self._reconcile_mcp_namespaces()
        snapshot = await self.mcp.discover_pending(refresh=refresh)
        self._queue_changed_http_relists(before_fps)
        await self._sync_mcps()
        return snapshot

    def _mark_dirty(self, attr: _CapabilityDirtyAttr) -> None:
        self._sync_revisions[attr] += 1
        setattr(self, attr, True)

    def mark_mcp_dirty(self) -> None:
        self._mark_dirty("_mcps_dirty")

    def mark_mcp_pins_dirty(self) -> None:
        self._mcp_pins_dirty = True

    def mark_capabilities_dirty(self) -> None:
        self._mark_dirty("_mcps_dirty")
        self._mark_dirty("_connectors_dirty")
        self._mark_dirty("_hooks_dirty")

    async def _try_sync(
        self, attr: _CapabilityDirtyAttr, write: Callable[[], Awaitable[None]]
    ) -> None:
        self._mark_dirty(attr)
        if not self._transport.started or self.active_turn_id is not None:
            return
        async with self._sync_locks[attr]:
            if not self._transport.started or self.active_turn_id is not None:
                return
            revision = self._sync_revisions[attr]
            try:
                await write()
            except HarnessTurnConflictError:
                return
            if self._sync_revisions[attr] == revision:
                setattr(self, attr, False)

    def note_core_mcps(
        self, server_names: Iterable[str], *, sync_http: bool = True
    ) -> None:
        self._core_mcp_servers = set(server_names)
        self.mcp.note_core_servers(self._core_mcp_servers)
        if sync_http:
            self._pending_http_relist.difference_update(self._core_mcp_servers)
            self._record_synced_http_fingerprints(self._core_mcp_servers)

    def _is_mcp_namespace_durable(self, server_name: str) -> bool:
        return (
            server_name in self._pins.persisted_mcp_namespaces
            or server_name in self._core_mcp_servers
        )

    async def push_mcp_capabilities(self) -> None:
        if self._mcps_dirty:
            await self._sync_mcps()
            return
        if self._mcp_pins_dirty or not self.mcp.namespaces_verified:
            await self._retry_mcp_pins()

    async def _retry_mcp_pins(self) -> None:
        if not self._transport.started or self.active_turn_id is not None:
            return
        if not self.mcp.namespaces_verified:
            if not await self._reconcile_mcp_namespaces():
                return
            await self._sync_mcps()
            return
        namespaces = self.mcp.assigned_namespaces()
        try:
            await self._pins.persist_mcp_namespaces(namespaces)
        except OSError:
            logger.warning(
                "Could not persist MCP namespaces for target Session %s; "
                "will retry on next sync",
                self.session_id,
                exc_info=True,
            )
            return
        if self.mcp.assigned_namespaces() == namespaces:
            self._mcp_pins_dirty = False
        # Re-enable/filter edits already mark _mcps_dirty, so key-set drift
        # detects retained placeholders that can now be dropped from Core.
        if self._core_mcp_servers != set(self.mcp.api_sources()):
            await self._sync_mcps()

    def _record_synced_http_fingerprints(self, names: Iterable[str]) -> None:
        fps = self._http_relist_fingerprints()
        for name in list(self._synced_http_fingerprints):
            if name not in self._core_mcp_servers:
                self._synced_http_fingerprints.pop(name, None)
        for name in names:
            if name in fps:
                self._synced_http_fingerprints[name] = fps[name]

    async def _push_core_mcps(
        self,
        write: Callable[[Mapping[str, ApiMcpSource]], Awaitable[None]],
        retain: Iterable[str] = (),
    ) -> None:
        before_core = set(self._core_mcp_servers)
        self._pending_http_relist.update(
            name
            for name, fp in self._http_relist_fingerprints().items()
            if name in self._synced_http_fingerprints
            and self._synced_http_fingerprints[name] != fp
        )
        pending = frozenset(self._pending_http_relist)
        epoch = self._http_relist_epoch

        async def _step(rec: set[str]) -> None:
            await write(sources := self.mcp.api_sources(retain=retain))
            self.note_core_mcps(sources, sync_http=False)
            to_relist = (pending & before_core & self._core_mcp_servers) - rec
            if self._http_relist_epoch == epoch:
                self._pending_http_relist.difference_update(pending - to_relist)
            self._record_synced_http_fingerprints(self._core_mcp_servers - to_relist)
            if (relist := self.relist_mcps) is not None and to_relist:
                if await relist(to_relist) is False:
                    self._mark_dirty("_mcps_dirty")
                    return
            if self._http_relist_epoch == epoch:
                self._pending_http_relist.difference_update(to_relist)
            self._record_synced_http_fingerprints(to_relist)

        await retry_legacy_host_collision(self.mcp, _step)

    async def _sync_mcps(self) -> None:
        write = self.write_mcps
        if write is None:
            self._mcps_dirty = False
            self._pending_http_relist.clear()
            self._synced_http_fingerprints.clear()
            return

        async def _write() -> None:
            if not await self._reconcile_mcp_namespaces():
                api_sources = self.mcp.api_sources(retain=self.mcp.verified_servers)
                if self.mcp.retains_verified_servers(api_sources):
                    await self._push_core_mcps(write, self.mcp.verified_servers)
                else:
                    self._mark_dirty("_mcps_dirty")
                return
            api_sources = self.mcp.api_sources()
            namespaces = self.mcp.assigned_namespaces()
            try:
                await self._pins.persist_mcp_namespaces(namespaces)
            except OSError:
                self._mcp_pins_dirty = True
                logger.warning(
                    "Could not persist MCP namespaces for target Session %s; "
                    "will retry on next sync",
                    self.session_id,
                    exc_info=True,
                )
                dropped = self._core_mcp_servers - api_sources.keys()
                unpersisted = dropped - self._pins.persisted_mcp_namespaces.keys()
                core_sources = self.mcp.api_sources(retain=unpersisted)
                if (
                    self._core_mcp_servers - core_sources.keys()
                    <= self._pins.persisted_mcp_namespaces.keys()
                ):
                    await self._push_core_mcps(write, unpersisted)
                else:
                    self._mark_dirty("_mcps_dirty")
                return
            if self.mcp.assigned_namespaces() == namespaces:
                self._mcp_pins_dirty = False
            await self._push_core_mcps(write)

        if self.active_turn_id is not None:
            await self._persist_mcp_namespaces_now()
        await self._try_sync("_mcps_dirty", _write)

    async def authorization_changed(
        self, *, name: str, descriptor_revision: str
    ) -> MCPRouteSnapshot:
        snapshot = await self.mcp.authorization_changed(
            name=name, descriptor_revision=descriptor_revision
        )
        if name in self._http_relist_fingerprints():
            self._queue_http_relist((name,))
        await self._sync_mcps()
        return snapshot

    async def suspend_mcp(
        self, *, name: str, tool_name: str | None
    ) -> MCPRouteSnapshot:
        snapshot = await self.mcp.suspend(name=name, tool_name=tool_name)
        await self._sync_mcps()
        return snapshot

    async def read_connectors(self) -> TargetConnectorRouteSnapshot:
        return await self.connectors.read()

    async def reconfigure_connectors(
        self,
        catalog: ResolvedConnectorCatalog,
        selection: ResolvedConnectorSelection,
        *,
        push_to_core: bool = True,
    ) -> TargetConnectorRouteSnapshot:
        snapshot = await self.connectors.reconfigure(
            catalog, selection, push_to_core=push_to_core
        )
        if push_to_core:
            await self._sync_connectors()
        else:
            self._mark_dirty("_connectors_dirty")
        return snapshot

    async def push_connector_capabilities(self) -> None:
        if self._connectors_dirty:
            await self._sync_connectors()

    async def push_hook_capabilities(self) -> None:
        if self._hooks_dirty:
            await self._sync_hooks()

    async def _sync_hooks(self) -> None:
        write = self.write_hooks
        if write is None:
            self._hooks_dirty = False
            return

        async def _write() -> None:
            context = self._context
            if context is None or context.hooks is None:
                return
            await write(
                target_hook_definitions(
                    context.hooks, client_hooks=getattr(context, "client_hooks", None)
                )
            )

        await self._try_sync("_hooks_dirty", _write)

    async def _sync_connectors(self) -> None:
        write = self.write_connectors
        if write is None:
            self._connectors_dirty = False
            return

        async def _write() -> None:
            await self.connectors.read()
            await write(self.connectors.agent_configuration())

        await self._try_sync("_connectors_dirty", _write)

    def hold_connector_calls(
        self, *, timeout_s: float
    ) -> AbstractAsyncContextManager[None]:
        return self.connectors.hold_calls(timeout_s=timeout_s)

    async def suspend_connectors(
        self, *, alias: str, tool_name: str | None
    ) -> TargetConnectorRouteSnapshot:
        snapshot = await self.connectors.suspend(alias=alias, tool_name=tool_name)
        await self._sync_connectors()
        return snapshot

    async def mcp_server_tools(self, server_name: str) -> tuple[MCPToolDescriptor, ...]:
        return await self.mcp.server_tools(server_name)

    async def _verify_mcp_app_server(self, server_name: str) -> None:
        if not self.mcp.namespaces_verified:
            await self._reconcile_mcp_namespaces(sync=True)
        if not self.mcp.is_namespace_verified(server_name):
            raise MCPAppToolDenied("Cannot verify hook namespace for this MCP server")
        if self._transport.started and not self._is_mcp_namespace_durable(server_name):
            await self._persist_mcp_namespaces_now()
            if not self._is_mcp_namespace_durable(server_name):
                raise MCPAppToolDenied(
                    "Cannot persist hook namespace for this MCP server"
                )

    async def read_mcp_resource(
        self, *, server_name: str, uri: str, admit: MCPReadAdmit
    ) -> JsonObject:
        await self._verify_mcp_app_server(server_name)
        return await self.mcp.read_resource(
            server_name=server_name, uri=uri, admit=admit
        )

    async def gate_mcp_app_tool_call(
        self, *, server_name: str, remote_name: str, arguments: JsonObject
    ) -> JsonObject:
        await self._verify_mcp_app_server(server_name)
        context = self._context
        hooks = None if context is None else context.hooks
        if hooks is None or not hooks.bindings:
            return arguments
        tools = await self.mcp.server_tools(server_name)
        tool = next((item for item in tools if item.remote_name == remote_name), None)
        if tool is None:
            raise MCPRuntimeFailure(
                "mcp_unknown_tool",
                f"Tool {remote_name!r} is not listed on MCP server {server_name!r}",
            )
        env = None if self._hook_env is None else self._hook_env()
        if env is None:
            raise MCPAppToolDenied("Hook environment unavailable for target Session")
        return await gate_target_mcp_app_tool_call(
            hooks,
            env=env,
            qualified_name=f"{tool.group_name}.{tool.programmatic_name}",
            arguments=dict(arguments),
            client_hooks=None if context is None else context.client_hooks,
        )

    async def call_mcp_server_tool(
        self,
        *,
        server_name: str,
        remote_name: str,
        arguments: JsonObject,
        admit: MCPCallAdmit,
    ) -> MCPNormalizedResult:
        return await self.mcp.call_server_tool(
            server_name=server_name,
            remote_name=remote_name,
            arguments=dict(arguments),
            admit=admit,
        )

    async def read_plugin_info(self) -> PluginInfo:
        if self.read_plugin_info_fn is None:
            return PluginInfo()
        return await self.read_plugin_info_fn()

    async def read_plugin_lock(self) -> PluginLockV1:
        return self._plugin_lock

    def set_plugin_lock(self, lock: PluginLockV1) -> None:
        self._plugin_lock = lock

    # Config and instructions: the Session keeps the Agent it started with, but
    # for its model, which ``SessionApiCommands`` writes.

    @property
    def core_config(self) -> RustHarnessConfig | None:
        return None

    @property
    def adapter_config(self) -> LocalRuntimeAdapterConfig | None:
        return None

    @property
    def derived(self) -> SessionConfig:
        """The settings Vibe derived last, such as the model's window and output bounds.

        The Agent is built from them when the Session starts, at its first
        command, so a model picked before it brings its own bounds.
        """
        return self._derived

    async def apply_config(
        self, config: SessionConfig, *, allow_reserved_turn: bool = False
    ) -> None:
        """Adopt ``config``, whose model settings the target accepted once started.

        A model of another provider moved the Session there (``follow_provider``).
        Its model is pinned only when the target took it: on a Session saved
        without its provider record, which keeps the model it runs, a reopen
        reads that model from the target instead (``TargetRuntimeHost.session_pins``).
        """
        self._derived = config
        await self.follow_provider(config)
        provider = self.provider
        if self._transport.started and provider == config.local.provider:
            await self.pin_model(config)

    def apply_adapter_config(self, adapter_config: LocalRuntimeAdapterConfig) -> None:
        return None

    async def check_config_fits(self, config: SessionConfig) -> None:
        """Refuse a model the conversation does not fit once the Session has started.

        The fit is checked by writing the model (``check_by_writing``): the
        target refuses one the context cannot move to, and leaves the Session
        as it was, so the pick is refused before it is saved, as Core refuses it
        on a local Session. A model of another provider moves the Session to
        that provider and its credential (``follow_provider``). During a Turn
        nothing is written: the pick waits for the Turn to end, where a refusal
        is reported.
        """
        write = self.check_by_writing
        if write is None:
            return
        if not self._transport.started:
            # Nothing is written before the start, which writes the pick: this
            # only refuses a provider it could not move to.
            await write(config)
            return
        try:
            await write(config)
            await self.follow_provider(config)
        except HarnessConfigurationRejectedError:
            raise
        except HarnessTurnConflictError:
            # The pick waits for the Turn to end, where a refusal is reported.
            return
        except HarnessSessionError:
            # Only a refusal refuses the change; the apply meets anything else.
            logger.warning(
                "Could not check a configuration on target Session %s",
                self.session_id,
                exc_info=True,
            )

    async def follow_provider(self, config: SessionConfig) -> None:
        """Run on ``config``'s provider, which the target took from a write of
        its model, or of a move to another folder.

        Called right after the write, before anything else runs: the next model
        call uses that provider's credential, and a reopen binds it too.
        """
        picked = config.local.provider
        move = self.move_provider
        if (
            not self._transport.started
            or self.provider in {None, picked}
            or move is None
        ):
            return
        self.provider = picked
        await move(picked)

    async def reconfigure_subagents(
        self, adapter_config: LocalRuntimeAdapterConfig
    ) -> None:
        return None

    async def reconfigure_system_instructions(self, instructions: str) -> None:
        return None

    async def record_live_agent_change(
        self, adapter_config: LocalRuntimeAdapterConfig
    ) -> None:
        turn_id = self.active_turn_id
        if turn_id is None:
            return
        existing = self._running_turn_agent
        if existing is not None and existing[0] == turn_id:
            if self._data_store is not None:
                await self._data_store.persist_running_turn_agent(existing)
            return
        applied = self._derived.local.active_agent
        if applied is not None:
            self._running_turn_agent = (turn_id, applied)
            if self._data_store is not None:
                await self._data_store.persist_running_turn_agent((turn_id, applied))

    # Context, notices and host effects

    async def inject_context(
        self, params: object, *, content_meta: JsonObject | None = None
    ) -> CommandResult[JsonObject]:
        """Give the model context it reads at the next Turn's start; start no Turn.

        It is a context-only ``turn/steer`` of no running Turn, which the
        target runtime keeps for the next Turn, across a reopen too. The
        target runtime records no history entry for it, so a context message
        (``as_message``), such as a queued message from another Session or a
        dropped reply's notice, is kept beside the Session as the entry the
        local runtime records (``keep_host_effect``). While a Turn runs it is
        refused, as on the local runtime.
        """
        if not isinstance(params, ContextInjectParams):
            raise TypeError(
                f"Expected ContextInjectParams, got {type(params).__name__}"
            )
        display = (
            params.user_display_content
            if params.as_message and isinstance(params, SessionMessageInjectParams)
            else None
        )
        content = with_display_content(
            await api_blocks(params.input, image_roots=self.image_source_roots), display
        )
        if content_meta:
            content = [with_block_meta(block, content_meta) for block in content]
        if (active_turn_id := self.active_turn_id) is not None:
            raise HarnessTurnConflictError(active_turn_id)
        await self._transport.request(
            "app_server/session/turn/steer",
            ApiTurnSteerParams(
                session_id=self.session_id,
                # A Turn that never runs, so the context waits for the next one.
                expected_turn_id=str(uuid4()),
                context_messages=[ContextMessage(content=content)],
            ),
            ApiTurnSteerResponse,
        )
        # The target runtime now keeps the Session, so Vibe's files are saved
        # too, as after a first Turn.
        self._ephemeral = False
        if not params.as_message:
            return CommandResult(response={"entries": []})
        entry = _context_message_entry(self.session_id, params, display)
        try:
            await self._keep_row(entry)
        except OSError:
            # The model has the context: failing the call would make a caller
            # that retries send it again.
            logger.warning(
                "Could not save context message %s of target Session %s",
                entry["id"],
                self.session_id,
                exc_info=True,
            )
        return CommandResult(response={"entries": [entry]})

    async def holds_images(self) -> bool:
        # Target Sessions emit image-replacement notices from the runtime itself.
        return False

    def publish_notice(
        self, message: str, *, level: str = "warning", code: str | None = None
    ) -> None:
        # Logged even when sent: the clients drop it while none is subscribed.
        logger.warning(
            "Notice for target Session %s (%s, %s): %s",
            self.session_id,
            level,
            code,
            message,
        )
        # The target runtime takes no notice from the app server, which sends it
        # to the clients itself, as the local runtime's notice reaches them.
        if (publish := self.publish_host_notice) is not None:
            publish(message, level, code)

    async def record_host_effect(self, record: HostEffectRecord) -> None:
        """Keep one terminal effect the app server authored in the transcript.

        The target runtime has no place for it, so the app server keeps it
        beside the Session (``HostEffectRows``) as the entry the local runtime
        keeps in its history, and joins it to the history it serves.
        """
        await self._keep_row({
            **record.model_dump(mode="json"),
            "type": "effect",
            "sessionId": self.session_id,
            "generationStatus": "completed",
            "relatedEntryId": None,
        })

    async def _keep_row(self, entry: JsonObject) -> None:
        keep = self.keep_host_effect
        if keep is None:
            raise RuntimeError(
                f"Target Session {self.session_id} has no adapter to keep its rows"
            )
        await keep(entry)


async def read_snapshot(
    transport: TargetSessionApiTransport,
    session_id: str,
    cwd: Path,
    limit: int,
    *,
    display_roots: Sequence[Path] | None = None,
) -> SessionSnapshot:
    """A target Session's state with its last ``limit`` history entries, as the
    local runtime would report it.
    """
    read, extensions = await transport.read_with_extensions(
        ApiSessionReadParams(
            session_id=session_id,
            history=PageRequest(limit=max(limit, 1)),
            turns=PageRequest(limit=1),
        )
    )
    roots: Sequence[Path] = [cwd] if display_roots is None else display_roots
    state = ApiSessionState(session_id, roots, inputs_from_history=True)
    await asyncio.to_thread(state.reset, read, extensions)
    # Raw entries that show nothing can leave the page without a public entry to
    # anchor the cursor of the older history on: go on, with pages twice as long
    # each time, until it holds one.
    older_limit = 2 * limit
    seen_cursors: set[str] = set()
    while (
        limit
        and (page := read.state.history) is not None
        and page.next_cursor is not None
        and not state.history
    ):
        seen_cursors.add(page.next_cursor)
        older = (
            await transport.request(
                "app_server/session/history/list",
                SessionHistoryListParams(
                    session_id=session_id,
                    page=PageRequest(limit=older_limit, cursor=page.next_cursor),
                ),
                SessionHistoryListResponse,
            )
        ).page
        if not older.items or older.next_cursor in seen_cursors:
            break
        older_limit *= 2
        page = page.model_copy(
            update={
                "items": [*page.items, *older.items],
                "next_cursor": older.next_cursor,
            }
        )
        read = read.model_copy(
            update={"state": read.state.model_copy(update={"history": page})}
        )
        await asyncio.to_thread(state.reset, read, extensions)
    runtime = state.runtime_state()
    shown = state.history[-limit:] if limit else []
    entries = [entry.model_dump(mode="json", by_alias=True) for entry in shown]
    history = runtime.history.model_copy(update={"entries": entries})
    # A tool's call and result are two raw entries and one public one, so the
    # page can show fewer than ``limit`` entries while older ones exist, and the
    # walk above can show more. The caller's probe entry, which says so when
    # the window is full, may be missing: the oldest entry returned marks that
    # older history may exist (older raw entries that show nothing would leave
    # it empty) (the caller reads the flag; the public cursor is that
    # entry's id). A caller that probes gets its own mark from the probe entry.
    older_exists = len(state.history) > len(shown) or (
        read.state.history is not None and read.state.history.next_cursor is not None
    )
    if shown and older_exists:
        history = history.model_copy(
            update={"cursor": history.cursor.model_copy(update={"before": shown[0].id})}
        )
    runtime = runtime.model_copy(update={"history": history})
    return SessionSnapshot(state=runtime, history_limit=limit, watermark=0)


async def read_first_prompt_preview(
    transport: TargetSessionApiTransport, session_id: str, cwd: Path
) -> str | None:
    """The preview of the first user message with text of the Session's first
    Turn; ``None`` while it has none.

    The oldest entries of a history may be context entries no Turn owns, as many
    as a Session's plugins and skills leave, so the first Turn's own entries are
    read instead, the first few of them.
    """
    turns = await transport.request(
        "app_server/session/turns/list",
        SessionTurnsListParams(
            session_id=session_id, page=PageRequest(limit=1, direction="forward")
        ),
        SessionTurnsListResponse,
    )
    if not turns.page.items:
        return None
    turn_id = turns.page.items[0].id
    cursor: str | None = None
    for _ in range(_FIRST_TURN_ENTRIES):
        # One entry a request: a Turn's later entries can hold tool outputs of
        # megabytes, which the first prompt never needs.
        listed = await transport.request(
            "app_server/session/history/list",
            SessionHistoryListParams(
                session_id=session_id,
                turn_id=turn_id,
                page=PageRequest(limit=1, direction="forward", cursor=cursor),
            ),
            SessionHistoryListResponse,
        )
        if preview := _first_prompt_of(listed.page.items, session_id, cwd):
            return preview
        cursor = listed.page.next_cursor
        if cursor is None:
            return None
    return None


def _first_prompt_of(
    entries: Sequence[HistoryEntry], session_id: str, cwd: Path
) -> str | None:
    # A user message can come only from these entries, and projecting a tool
    # entry counts it in the tool presentation telemetry. Context entries stay
    # because the projection resolves a message's input from them.
    messages = [
        entry
        for entry in entries
        if is_user_message(entry) or isinstance(entry, InputContextMessageHistoryEntry)
    ]
    projection = ApiHistoryProjection(session_id, [cwd], inputs_from_history=True)
    rows = projection.reset(messages)
    return (
        first_user_message_preview([
            row.model_dump(mode="json", by_alias=True)
            for row in rows
            if getattr(row, "role", None) == "user"
        ])
        or None
    )


def model_change_refusal() -> HarnessConfigurationRejectedError:
    """Why a Session saved without its provider record, which keeps the model
    it runs, cannot take another model.
    """
    return HarnessConfigurationRejectedError(
        "This Session was saved without the provider it runs on, so its"
        " model cannot change: start a new Session to use another model"
    )


def _context_message_entry(
    session_id: str, params: ContextInjectParams, display: UserDisplayContent | None
) -> JsonObject:
    """The entry the local runtime records for a context message: a user
    message of no Turn, written by the harness, so it opens no Turn.
    """
    at = now_ms()
    entry = PublicMessageEntry(
        id=params.client_user_message_id or f"context-{uuid4().hex}",
        session_id=session_id,
        created_at=at,
        updated_at=at,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        role="user",
        content=params.input,
        source="harness",
        user_display_content=display,
    )
    return entry.model_dump(mode="json", by_alias=True, exclude_none=True)


async def retry_legacy_host_collision[T](
    mcp: TargetSessionMCP, step: Callable[[set[str]], Awaitable[T]]
) -> T:
    rec: set[str] = set()
    while True:
        try:
            return await step(rec)
        except Exception as exc:
            if (name := mcp.match_legacy_host_collision(exc)) is None:
                raise
            mcp.mark_legacy_host_server(name)
            rec.add(name)


__all__ = [
    "TargetRuntimeSession",
    "model_change_refusal",
    "read_first_prompt_preview",
    "read_snapshot",
    "retry_legacy_host_collision",
]
