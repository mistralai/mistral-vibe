"""The ``RuntimeSessionPort`` of a target runtime Session.

Turns, approvals, reads and events use the Session API path. This class serves
the rest: identity, active Turn, context between Turns, pins, MCP, connectors,
empty answers for plugins, and refusals for everything else. There is no
prompt queue: a prompt is started if the Session is idle and refused otherwise.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Never
from uuid import uuid4

from mistralai.vibe.harness.app_server.session.transport import SessionTurnActiveError

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    ContentBlockAdapter,
    PageRequest,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    ContextMessage,
    SessionReadParams as ApiSessionReadParams,
    TurnStartParams as ApiTurnStartParams,
    TurnSteerParams as ApiTurnSteerParams,
    TurnSteerResponse as ApiTurnSteerResponse,
)
from mistralai_vibe_local_harness.session_protocol import (
    TURN_QUEUE_MAX_ITEMS,
    SessionReadResult,
    SessionSnapshot,
    TurnEnqueueResponse,
    TurnQueue,
    TurnQueueReadResponse,
)
from mistralai_vibe_local_harness.vibe import (
    ConnectorRouteSnapshot,
    HarnessConfigurationRejectedError,
    HarnessSessionError,
    HarnessTurnConflictError,
    MCPRouteSnapshot,
    SessionWorkspace,
)
from mistralai_vibe_local_harness.vibe._storage import PluginLockV1, SessionPin
from vibe.app_server._mcp_app_requests import UNAVAILABLE
from vibe.app_server._runtime_host_port import (
    TARGET_RUNTIME_UNSUPPORTED,
    LocalOnlyOperation,
    target_unsupported,
)
from vibe.app_server._session_api_commands import api_blocks, refuse_images_not_inline
from vibe.app_server._session_api_session import ApiSessionState
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._session_commands import CommandResult
from vibe.app_server._session_message import SessionMessageInjectParams
from vibe.app_server._target_display_content import (
    invoked_skill_context_message,
    with_block_meta,
    with_display_content,
)
from vibe.app_server._target_images import inline_image_files
from vibe.app_server._target_session_errors import session_refusals
from vibe.app_server._time import now_ms
from vibe.app_server.models import PublicEntryGenerationStatus, PublicMessageEntry
from vibe.app_server.protocol import ContextInjectParams, ProtocolErrorCode
from vibe.observability.logging import logger
from vibe.user_content import UserDisplayContent

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.protocol import RustHarnessConfig
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        McpSourceConfiguration as ApiMcpSource,
        MistralConnectorConfiguration as ApiConnectorConfig,
    )
    from mistralai_vibe_local_harness.session_protocol import (
        HostEffectRecord,
        JsonObject,
        PluginInfo,
        SessionReadParams,
        TurnEnqueueParams,
    )
    from mistralai_vibe_local_harness.vibe import (
        HarnessSessionSubscription,
        LocalRuntimeAdapterConfig,
        ResolvedConnectorCatalog,
        ResolvedConnectorSelection,
        ResolvedMCPCatalog,
        SessionConfig,
    )
    from mistralai_vibe_local_harness.vibe._mcp_models import (
        MCPCallAdmit,
        MCPReadAdmit,
        MCPToolDescriptor,
    )
    from vibe.app_server._target_connectors import TargetSessionConnectors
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


class TargetRuntimeSession:  # noqa: PLR0904 - implements RuntimeSessionPort
    """One root Session of the target runtime."""

    def __init__(  # noqa: PLR0913 - one collaborator per concern, all keyword-only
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
        attachments_root: Path | None = None,
        workspace_roots: tuple[Path, ...] = (),
    ) -> None:
        self._transport = transport
        self._attachments_root = attachments_root
        self._workspace_roots = workspace_roots
        self._widened_roots: tuple[Path, ...] = ()
        self.mcp = mcp
        self.connectors = connectors
        self._observations = observations
        self._pins = pins
        self._derived = derived
        self._context: UnifiedSessionContext | None = None
        self.provider = provider
        """The provider the Session runs on; ``None`` until it starts."""
        self.check_by_writing: Callable[[SessionConfig], Awaitable[None]] | None = None
        """Writes a configuration's model, which the target refuses when the
        context does not fit it; set by the store once its commands exist."""
        self.write_mcps: (
            Callable[[Mapping[str, ApiMcpSource]], Awaitable[None]] | None
        ) = None
        self._mcps_dirty = False
        self.write_connectors: (
            Callable[[ApiConnectorConfig | None], Awaitable[None]] | None
        ) = None
        self._connectors_dirty = False
        self._sync_locks: dict[
            Literal["_mcps_dirty", "_connectors_dirty"], asyncio.Lock
        ] = {"_mcps_dirty": asyncio.Lock(), "_connectors_dirty": asyncio.Lock()}
        self._sync_revisions: dict[Literal["_mcps_dirty", "_connectors_dirty"], int] = {
            "_mcps_dirty": 0,
            "_connectors_dirty": 0,
        }
        self.keep_host_effect: Callable[[JsonObject], Awaitable[None]] | None = None
        """Keeps a transcript row the app server authored, a public entry, and
        shows it; set by the adapter that hosts this Session."""
        self._on_shutdown = on_shutdown
        self._workspace = SessionWorkspace(cwd=Path(cwd))
        self._start_folder: tuple[Path, str] | None = None
        self._start_waits_for: Callable[[], Awaitable[object]] | None = None
        self._ephemeral = ephemeral
        self._started_by_session_id = started_by_session_id
        self._ended_left_turn = ended_left_turn
        self._shutdown_done = False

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
        return self.active_turn_id is not None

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
            )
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
                await self.connectors.aclose()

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
            msg = invoked_skill_context_message(context_entry)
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
        self._workspace = SessionWorkspace(cwd=Path(cwd))
        self._workspace_roots = derivation.adapter_config.workspace.roots
        self._context = context
        self._derived = derivation.session_config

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
            self._workspace_roots,
            self._context,
            self._derived,
            self._start_folder,
        )
        self.moved_to(cwd, context, derivation)
        self._start_folder = (Path(cwd), derivation.core_config.system_instructions)

        def undo() -> None:
            (
                self._workspace,
                self._workspace_roots,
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
        # The target runtime keeps the workspace it was started with, so the
        # folders a client names beside its cwd stay out of its reach, but an
        # image file there is read, as on the local runtime.
        self._widened_roots = tuple(dict.fromkeys((*self._widened_roots, *roots)))
        return False

    @property
    def image_source_roots(self) -> tuple[Path, ...]:
        """Where an image file may be read from: the workspace roots, the folders
        a client widened the Session with, and the Session's attachments folder.
        """
        attachments = (
            () if self._attachments_root is None else (self._attachments_root,)
        )
        return (
            *self._workspace.roots,
            *self._workspace_roots,
            *self._widened_roots,
            *attachments,
        )

    @property
    def widened_roots(self) -> tuple[Path, ...]:
        return ()

    def pin(self, pin: SessionPin) -> str | None:
        return self._pins.get(pin)

    async def persist_pin(self, pin: SessionPin, value: str) -> bool:
        return await self._pins.persist(pin, value)

    async def save_pins(self, started_on: SessionConfig) -> None:
        """Save the pins picked before the Session started, and each later one.

        The model pin names the model it started on, whatever started it: a
        Turn, a ``!`` command or added context.
        """
        await self.pin_model(started_on)
        await self._pins.save_started()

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

    async def read_mcp(self) -> MCPRouteSnapshot:
        return await self.mcp.read()

    async def reconfigure_mcp(
        self,
        configuration: ResolvedMCPCatalog,
        *,
        force_remote_discovery: bool,
        push_to_core: bool = True,
        cached_only: bool = False,
    ) -> MCPRouteSnapshot:
        snapshot = await self.mcp.reconfigure(
            configuration,
            force_remote_discovery=force_remote_discovery,
            cached_only=cached_only,
        )
        if push_to_core:
            await self._sync_mcps()
        else:
            self._mark_dirty("_mcps_dirty")
        return snapshot

    async def discover_pending_mcp(self, *, refresh: bool = True) -> MCPRouteSnapshot:
        snapshot = await self.mcp.discover_pending(refresh=refresh)
        await self._sync_mcps()
        return snapshot

    def _mark_dirty(self, attr: Literal["_mcps_dirty", "_connectors_dirty"]) -> None:
        self._sync_revisions[attr] += 1
        setattr(self, attr, True)

    def mark_capabilities_dirty(self) -> None:
        self._mark_dirty("_mcps_dirty")
        self._mark_dirty("_connectors_dirty")

    async def _try_sync(
        self,
        attr: Literal["_mcps_dirty", "_connectors_dirty"],
        write: Callable[[], Awaitable[None]],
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

    async def push_mcp_capabilities(self) -> None:
        if self._mcps_dirty:
            await self._sync_mcps()

    async def _sync_mcps(self) -> None:
        write = self.write_mcps
        if write is None:
            self._mcps_dirty = False
            return
        await self._try_sync("_mcps_dirty", lambda: write(self.mcp.api_sources()))

    async def authorization_changed(
        self, *, name: str, descriptor_revision: str
    ) -> MCPRouteSnapshot:
        snapshot = await self.mcp.authorization_changed(
            name=name, descriptor_revision=descriptor_revision
        )
        await self._sync_mcps()
        return snapshot

    async def suspend_mcp(
        self, *, name: str, tool_name: str | None
    ) -> MCPRouteSnapshot:
        snapshot = await self.mcp.suspend(name=name, tool_name=tool_name)
        await self._sync_mcps()
        return snapshot

    async def read_connectors(self) -> ConnectorRouteSnapshot:
        return await self.connectors.read()

    async def reconfigure_connectors(
        self,
        catalog: ResolvedConnectorCatalog,
        selection: ResolvedConnectorSelection,
        *,
        push_to_core: bool = True,
    ) -> ConnectorRouteSnapshot:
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

    async def _sync_connectors(self) -> None:
        write = self.write_connectors
        if write is None:
            self._connectors_dirty = False
            return

        async def _write() -> None:
            await self.connectors.read()
            await write(self.connectors.api_configuration())

        await self._try_sync("_connectors_dirty", _write)

    def hold_connector_calls(
        self, *, timeout_s: float
    ) -> AbstractAsyncContextManager[None]:
        return self.connectors.hold_calls(timeout_s=timeout_s)

    async def suspend_connectors(
        self, *, alias: str, tool_name: str | None
    ) -> ConnectorRouteSnapshot:
        snapshot = await self.connectors.suspend(alias=alias, tool_name=tool_name)
        await self._sync_connectors()
        return snapshot

    async def mcp_server_tools(self, server_name: str) -> tuple[MCPToolDescriptor, ...]:
        return await self.mcp.server_tools(server_name)

    async def read_mcp_resource(
        self, *, server_name: str, uri: str, admit: MCPReadAdmit
    ) -> Never:
        _mcp_apps_unsupported()

    async def gate_mcp_app_tool_call(
        self, *, server_name: str, remote_name: str, arguments: JsonObject
    ) -> Never:
        _mcp_apps_unsupported()

    async def call_mcp_server_tool(
        self,
        *,
        server_name: str,
        remote_name: str,
        arguments: JsonObject,
        admit: MCPCallAdmit,
    ) -> Never:
        _mcp_apps_unsupported()

    async def read_plugin_info(self) -> PluginInfo:
        target_unsupported("Plugin information")

    async def read_plugin_lock(self) -> PluginLockV1:
        return PluginLockV1(plugins=[])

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

        Its model is pinned only when the target took it: one of another
        provider writes nothing, and on a Session saved without its provider
        record, which keeps the model it runs, a reopen reads that model from
        the target instead (``TargetRuntimeHost.session_pins``).
        """
        self._derived = config
        provider = self.provider
        if self._transport.started and provider == config.local.provider:
            await self.pin_model(config)

    def apply_adapter_config(self, adapter_config: LocalRuntimeAdapterConfig) -> None:
        return None

    async def check_config_fits(self, config: SessionConfig) -> None:
        """Refuse a model of another provider once the Session starts, and a
        model the conversation does not fit once it has started.

        The Session keeps the provider, and so the credential, it started with.
        The fit is checked by writing the model (``check_by_writing``): the
        target refuses one the context cannot move to, and leaves the Session
        as it was, so the pick is refused before it is saved, as Core refuses it
        on a local Session. During a Turn nothing is written: the pick waits
        for the Turn to end, where a refusal is reported.
        """
        provider = self.provider
        if provider is not None and config.local.provider != provider:
            raise model_change_refusal(provider, config.local.provider)
        write = self.check_by_writing
        if write is None or not self._transport.started:
            return
        try:
            await write(config)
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

    async def reconfigure_subagents(
        self, adapter_config: LocalRuntimeAdapterConfig
    ) -> None:
        return None

    async def reconfigure_system_instructions(self, instructions: str) -> None:
        return None

    async def record_live_agent_change(
        self, adapter_config: LocalRuntimeAdapterConfig
    ) -> None:
        return None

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
        return False

    def publish_notice(
        self, message: str, *, level: str = "warning", code: str | None = None
    ) -> None:
        # Target Sessions have no notice entries yet, so log it.
        logger.warning(
            "Notice for target Session %s (%s, %s): %s",
            self.session_id,
            level,
            code,
            message,
        )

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


def _mcp_apps_unsupported() -> Never:
    raise SessionBackendError(
        ProtocolErrorCode.NOT_IMPLEMENTED,
        "MCP Apps are not supported on target Sessions yet.",
        {"code": UNAVAILABLE, "reason": TARGET_RUNTIME_UNSUPPORTED},
        expected=True,
    )


async def read_snapshot(
    transport: TargetSessionApiTransport, session_id: str, cwd: Path, limit: int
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
    state = ApiSessionState(session_id, [cwd], inputs_from_history=True)
    await asyncio.to_thread(state.reset, read, extensions)
    runtime = state.runtime_state()
    entries = [
        entry.model_dump(mode="json", by_alias=True)
        for entry in (state.history[-limit:] if limit else [])
    ]
    runtime = runtime.model_copy(
        update={"history": runtime.history.model_copy(update={"entries": entries})}
    )
    return SessionSnapshot(state=runtime, history_limit=limit, watermark=0)


def model_change_refusal(
    provider: str | None, picked: str
) -> HarnessConfigurationRejectedError:
    """Why a started Session cannot take a model of provider ``picked``.

    ``provider`` is the one it started on; None for a Session saved without
    its provider record, which keeps the model it runs.
    """
    if provider is None:
        return HarnessConfigurationRejectedError(
            "This Session was saved without the provider it runs on, so its"
            " model cannot change: start a new Session to use another model"
        )
    return HarnessConfigurationRejectedError(
        f"This Session runs on provider '{provider}' and cannot switch to a model"
        f" of provider '{picked}': start a new Session to use it"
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


__all__ = ["TargetRuntimeSession", "model_change_refusal", "read_snapshot"]
