"""The ``RuntimeSessionPort`` of a target runtime Session.

Turns, approvals, reads and events use the Session API path. This class serves
the rest: identity, active Turn, context between Turns, empty answers for MCP,
connectors, plugins and pins, and refusals for everything else. There is no
prompt queue: a prompt is started if the Session is idle and refused otherwise.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, aclosing, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Never
from uuid import uuid4

from mistralai.vibe.harness.app_server.session.transport import SessionTurnActiveError

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    ContentBlock,
    PageRequest,
    TextContentBlock,
    UnknownValue,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    BackgroundProcessOutputChunk,
    ContextMessage,
    SessionReadParams as ApiSessionReadParams,
    TurnStartParams as ApiTurnStartParams,
    TurnSteerParams as ApiTurnSteerParams,
    TurnSteerResponse as ApiTurnSteerResponse,
)
from mistralai_vibe_local_harness.session_protocol import (
    TURN_QUEUE_MAX_ITEMS,
    BackgroundProcessOutputAvailable,
    BackgroundProcessOutputRead,
    BackgroundProcessOutputResult,
    BackgroundProcessOutputUnavailable,
    BackgroundProcessStopResult,
    SessionReadResult,
    SessionSnapshot,
    TextContentBlock as ProtocolTextContentBlock,
    TurnEnqueueResponse,
    TurnQueue,
    TurnQueueReadResponse,
)
from mistralai_vibe_local_harness.vibe import (
    ConnectorRouteSnapshot,
    HarnessSessionError,
    HarnessTurnConflictError,
    MCPRouteSnapshot,
    SessionWorkspace,
)
from mistralai_vibe_local_harness.vibe._storage import PluginLockV1
from vibe.app_server._runtime_host_port import LocalOnlyOperation, target_unsupported
from vibe.app_server._session_api_commands import api_blocks
from vibe.app_server._session_api_session import ApiSessionState
from vibe.app_server._session_commands import CommandResult
from vibe.app_server._target_session_errors import process_refusals
from vibe.app_server.protocol import ContextInjectParams, ProtocolErrorCode
from vibe.observability.logging import logger

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.protocol import RustHarnessConfig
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
    from mistralai_vibe_local_harness.vibe._storage import SessionPin
    from vibe.app_server._target_observations import TargetObservationQueue
    from vibe.app_server._target_session_transport import TargetSessionApiTransport

_MOVING: LocalOnlyOperation = "Moving a Session to another folder"
_EMPTY_QUEUE = TurnQueue(items=[], paused=False, max_items=TURN_QUEUE_MAX_ITEMS)
_FIRST_OUTPUT_WAIT_MS = 500
"""The least an output read waits for the stream's first chunk, which comes at
once when output is already there."""
_FULL_CHUNK_BYTES = 64_000 - 2 * 3
"""A chunk this long was cut at the stream's page size, the largest page a
client may ask for: more output may wait. A page after a gap can lose part of
a character at each end. A shorter chunk means the stream had caught up with
the output written. The stream's page size and its cursor, read as a byte
offset, are the target runtime's: the backend contract test
``test_a_read_from_the_end_gets_the_newest_output_and_a_read_how_far_behind_it_is``
fails if either changes."""
_NEXT_CHUNK_WAIT_S = 0.05
"""How long a read waits for a chunk after a full one: output already written
comes at once."""
_READ_LIMIT_S = 5.0
"""How long a read keeps taking full chunks. A read stopped by it reports one
byte more than it read, so the reader knows newer output waits."""
_NO_MCP = MCPRouteSnapshot(
    catalog_revision="", route_revision="", groups=(), routes={}, sources=()
)
_NO_CONNECTORS = ConnectorRouteSnapshot(
    catalog_revision="",
    selection_revision="",
    route_revision="",
    groups=(),
    routes={},
    sources=(),
)


class TargetRuntimeSession:  # noqa: PLR0904 - implements RuntimeSessionPort
    """One root Session of the target runtime."""

    def __init__(
        self,
        transport: TargetSessionApiTransport,
        *,
        cwd: str,
        ephemeral: bool,
        started_by_session_id: str | None,
        ended_left_turn: bool,
        on_shutdown: Callable[[], None],
        derived: LocalRuntimeAdapterConfig,
        observations: TargetObservationQueue,
    ) -> None:
        self._transport = transport
        self._observations = observations
        self._derived = derived
        self._on_shutdown = on_shutdown
        self._workspace = SessionWorkspace(cwd=Path(cwd))
        self._ephemeral = ephemeral
        self._started_by_session_id = started_by_session_id
        self._ended_left_turn = ended_left_turn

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

    async def read(self, params: SessionReadParams) -> SessionReadResult:
        """The Session as the local runtime would report it."""
        read, extensions = await self._transport.read_with_extensions(
            ApiSessionReadParams(
                session_id=self.session_id,
                history=PageRequest(limit=max(params.history_limit, 1)),
                turns=PageRequest(limit=1),
            )
        )
        state = ApiSessionState(self.session_id, [self._workspace.cwd])
        await asyncio.to_thread(state.reset, read, extensions)
        runtime = state.runtime_state()
        limit = params.history_limit
        entries = [
            entry.model_dump(mode="json", by_alias=True)
            for entry in (state.history[-limit:] if limit else [])
        ]
        runtime = runtime.model_copy(
            update={"history": runtime.history.model_copy(update={"entries": entries})}
        )
        return SessionReadResult(
            snapshot=SessionSnapshot(state=runtime, history_limit=limit, watermark=0)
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

    async def start_turn(self, params: object) -> Never:
        target_unsupported("A Turn with Vibe display content")

    async def start_scheduled_turn(self, params: object, loop_id: str) -> Never:
        target_unsupported("Scheduled prompts")

    async def steer_turn(self, params: object) -> Never:
        target_unsupported("Steering with Vibe display content")

    async def interrupt_turn(self, params: object) -> Never:
        target_unsupported("Interrupting outside the Session API")

    async def respond_to_callback(self, params: object) -> Never:
        target_unsupported("Answering a callback outside the Session API")

    async def compact(self, params: object) -> Never:
        target_unsupported("Compaction outside the Session API")

    async def shutdown(self) -> None:
        self._on_shutdown()

    # Background processes

    async def stop_background_process(
        self, process_id: str
    ) -> BackgroundProcessStopResult:
        with process_refusals(process_id):
            stopped = await self._transport.stop_background_process(process_id)
        process = stopped.process
        # The stop returns the process once it has ended: an end status a newer
        # runtime added, which clients do not know, reads as ``stopped``.
        status = (
            "stopped" if isinstance(process.status, UnknownValue) else process.status
        )
        return BackgroundProcessStopResult.model_validate({
            "processId": process.process_id,
            "status": status,
            "exitCode": process.exit_code,
        })

    async def read_background_process_output(
        self, request: BackgroundProcessOutputRead
    ) -> BackgroundProcessOutputResult:
        """One page of a process's output, read from the Session API's output stream.

        The stream's cursor is the byte offset its chunk ends at, so pages keep
        the byte cursors clients use. The stream starts from the oldest output
        still kept: a ``from_end`` read follows it while its chunks are full,
        up to the output already written, and keeps the last ``max_bytes``. A
        read whose page was full also takes the next chunk, so
        ``bytes_available`` shows the reader is behind.
        """
        process_id = request.process_id
        after = None if request.from_end or request.cursor == 0 else request.cursor
        chunks = self._transport.read_background_process_output(
            process_id, after_cursor=None if after is None else str(after)
        )
        try:
            with process_refusals(process_id):
                async with aclosing(chunks):
                    output = await _read_output(chunks, request)
        except HarnessSessionError as exc:
            if exc.code != "process_output_unavailable":
                raise
            return BackgroundProcessOutputUnavailable(process_id=process_id)
        if output is None:
            cursor = after or 0
            return BackgroundProcessOutputAvailable(
                process_id=process_id,
                output_base64="",
                output_start_cursor=cursor,
                next_cursor=cursor,
                bytes_available=cursor,
                has_more=False,
                truncated_before=False,
                is_final=False,
            )
        return output.page(request)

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
        if len(params.entries) != 1 or params.entries[0].role != "user":
            target_unsupported("Queueing context entries")
        entry = params.entries[0]
        message: list[ContentBlock] = []
        for block in entry.content:
            if not isinstance(block, ProtocolTextContentBlock):
                target_unsupported("Images and resources in a queued prompt")
            message.append(TextContentBlock(text=block.text))
        entry_id = entry.entry_id or str(uuid4())
        try:
            await self._transport.start_queued_turn(
                ApiTurnStartParams(
                    idempotency_key=params.idempotency_key,
                    session_id=self.session_id,
                    message_entry_id=entry_id,
                    message=message,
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
        # folders a client names beside its cwd stay out of its reach.
        return False

    @property
    def widened_roots(self) -> tuple[Path, ...]:
        return ()

    def pin(self, pin: SessionPin) -> str | None:
        return None

    async def persist_pin(self, pin: SessionPin, value: str) -> bool:
        return False

    async def promote(self) -> Never:
        target_unsupported("Saving a Session from the server")

    # MCP, connectors and plugins: a core-only Session binds none.

    @property
    def mcp_discovery_due(self) -> bool:
        return False

    @property
    def mcp_servers_failing(self) -> frozenset[str]:
        return frozenset()

    async def read_mcp(self) -> MCPRouteSnapshot:
        return _NO_MCP

    async def reconfigure_mcp(
        self,
        configuration: ResolvedMCPCatalog,
        *,
        force_remote_discovery: bool,
        push_to_core: bool = True,
        cached_only: bool = False,
    ) -> MCPRouteSnapshot:
        return _NO_MCP

    async def discover_pending_mcp(self, *, refresh: bool = True) -> MCPRouteSnapshot:
        return _NO_MCP

    async def push_mcp_capabilities(self) -> None:
        return None

    async def authorization_changed(
        self, *, name: str, descriptor_revision: str
    ) -> MCPRouteSnapshot:
        return _NO_MCP

    async def suspend_mcp(
        self, *, name: str, tool_name: str | None
    ) -> MCPRouteSnapshot:
        return _NO_MCP

    async def read_connectors(self) -> ConnectorRouteSnapshot:
        return _NO_CONNECTORS

    async def reconfigure_connectors(
        self,
        catalog: ResolvedConnectorCatalog,
        selection: ResolvedConnectorSelection,
        *,
        push_to_core: bool = True,
    ) -> ConnectorRouteSnapshot:
        return _NO_CONNECTORS

    async def push_connector_capabilities(self) -> None:
        return None

    def hold_connector_calls(
        self, *, timeout_s: float
    ) -> AbstractAsyncContextManager[None]:
        return nullcontext()

    async def suspend_connectors(
        self, *, alias: str, tool_name: str | None
    ) -> ConnectorRouteSnapshot:
        return _NO_CONNECTORS

    async def mcp_server_tools(self, server_name: str) -> tuple[MCPToolDescriptor, ...]:
        return ()

    async def read_mcp_resource(
        self, *, server_name: str, uri: str, admit: MCPReadAdmit
    ) -> Never:
        target_unsupported("MCP Apps")

    async def gate_mcp_app_tool_call(
        self, *, server_name: str, remote_name: str, arguments: JsonObject
    ) -> Never:
        target_unsupported("MCP Apps")

    async def call_mcp_server_tool(
        self,
        *,
        server_name: str,
        remote_name: str,
        arguments: JsonObject,
        admit: MCPCallAdmit,
    ) -> Never:
        target_unsupported("MCP Apps")

    async def read_plugin_info(self) -> PluginInfo:
        target_unsupported("Plugin information")

    async def read_plugin_lock(self) -> PluginLockV1:
        return PluginLockV1(plugins=[])

    # Config and instructions: the Session keeps the Agent it started with.

    @property
    def core_config(self) -> RustHarnessConfig | None:
        return None

    @property
    def adapter_config(self) -> LocalRuntimeAdapterConfig | None:
        return None

    @property
    def derived(self) -> LocalRuntimeAdapterConfig:
        """The settings Vibe derived last, such as the model's output bounds.

        The Agent is built from them when the Session starts, at its first
        command, so a model picked before it brings its own bounds.
        """
        return self._derived

    async def apply_config(
        self, config: SessionConfig, *, allow_reserved_turn: bool = False
    ) -> None:
        self._derived = config.local

    def apply_adapter_config(self, adapter_config: LocalRuntimeAdapterConfig) -> None:
        return None

    async def check_config_fits(self, config: SessionConfig) -> None:
        return None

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

    async def inject_context(self, params: object) -> CommandResult[JsonObject]:
        """Give the model context it reads at the next Turn's start; start no Turn.

        It is a context-only ``turn/steer`` of no running Turn, which the
        target runtime keeps for the next Turn, across a reopen too. The
        history records nothing. While a Turn runs it is refused, as on the
        local runtime.
        """
        if not isinstance(params, ContextInjectParams):
            raise TypeError(
                f"Expected ContextInjectParams, got {type(params).__name__}"
            )
        if params.as_message:
            target_unsupported("A context message in the history")
        content = api_blocks(params.input)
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
        return CommandResult(response={"entries": []})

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
        """Not kept: target Sessions have no host effect entries yet.

        The live event stream already showed the effect, so it is only
        missing after a reopen.
        """
        return None


@dataclass(slots=True)
class _Output:
    """Output read from the stream: contiguous bytes ending at byte ``end``."""

    data: bytes
    end: int
    oldest: int
    """Where the read's output starts: for a ``from_end`` read, the oldest output
    kept, moved up when the stream skips output."""
    truncated_before: bool
    ended: bool
    cut_short: bool = False
    """The read stopped at its time limit while more output may wait."""

    @classmethod
    def first(cls, chunk: BackgroundProcessOutputChunk) -> _Output:
        data = base64.b64decode(chunk.output_base64)
        end = int(chunk.cursor)
        return cls(data, end, end - len(data), chunk.truncated_before, chunk.ended)

    def add(self, chunk: BackgroundProcessOutputChunk, *, keep: int | None) -> None:
        """Append ``chunk``, keeping only the last ``keep`` bytes when set."""
        data = base64.b64decode(chunk.output_base64)
        # The stream skipped output the reader fell behind on: start over, from
        # the oldest output still kept.
        if chunk.truncated_before:
            self.data = data
            self.oldest = int(chunk.cursor) - len(data)
        else:
            self.data += data
        if keep is not None:
            self.data = self.data[-keep:]
        self.end = int(chunk.cursor)
        self.truncated_before = self.truncated_before or chunk.truncated_before
        self.ended = chunk.ended

    @property
    def start(self) -> int:
        return self.end - len(self.data)

    def page(
        self, request: BackgroundProcessOutputRead
    ) -> BackgroundProcessOutputAvailable:
        """The page ``request`` asks for, as the local runtime pages it."""
        if request.from_end:
            data = self.data[-request.max_bytes :]
            start = self.end - len(data)
            has_more = start > self.oldest
        else:
            data = self.data[: request.max_bytes]
            start = self.start
            has_more = start + len(data) < self.end
        return BackgroundProcessOutputAvailable(
            process_id=request.process_id,
            output_base64=base64.b64encode(data).decode("ascii"),
            output_start_cursor=start,
            next_cursor=start + len(data),
            bytes_available=self.end + 1 if self.cut_short else self.end,
            has_more=has_more,
            truncated_before=self.truncated_before,
            is_final=self.ended,
        )


async def _read_output(
    chunks: AsyncIterator[BackgroundProcessOutputChunk],
    request: BackgroundProcessOutputRead,
) -> _Output | None:
    """The chunks a read takes: the first within the read's wait, then, while
    the last was full, those already written: to the end for a ``from_end``
    read, one page past the first otherwise.
    """
    first = await _next_chunk(
        chunks, max(request.wait_ms, _FIRST_OUTPUT_WAIT_MS) / 1000
    )
    if first is None:
        return None
    output = _Output.first(first)
    keep = request.max_bytes if request.from_end else None
    last = first
    deadline = asyncio.get_running_loop().time() + _READ_LIMIT_S
    while (
        not output.ended
        and len(base64.b64decode(last.output_base64)) >= _FULL_CHUNK_BYTES
        and (request.from_end or len(output.data) <= request.max_bytes)
    ):
        if asyncio.get_running_loop().time() >= deadline:
            output.cut_short = True
            break
        chunk = await _next_chunk(chunks, _NEXT_CHUNK_WAIT_S)
        # A follow read ends its page at a gap: the next read reports it.
        if chunk is None or (chunk.truncated_before and not request.from_end):
            break
        output.add(chunk, keep=keep)
        last = chunk
    return output


async def _next_chunk(
    chunks: AsyncIterator[BackgroundProcessOutputChunk], seconds: float
) -> BackgroundProcessOutputChunk | None:
    """The stream's next chunk, or None when none comes within ``seconds``."""
    try:
        async with asyncio.timeout(seconds):
            return await anext(chunks, None)
    except TimeoutError:
        return None


__all__ = ["TargetRuntimeSession"]
