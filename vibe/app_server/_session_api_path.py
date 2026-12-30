"""The adapter's Session API path: reads, events and compaction.

``SessionApiPath`` holds what the adapter needs only when a Session talks to
the local runtime through the Session API: the stream followers, each
Session's API state, the compaction hold and the reads waiting on the stream.
It translates through the adapter it belongs to, so both paths share the
snapshot translation, callbacks, telemetry and child summaries.

The adapter imports this module only on the Session API path, so a Session on
the direct path does not load the Session API.
"""

from __future__ import annotations

import asyncio
import collections
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
import logging
import posixpath
from typing import TYPE_CHECKING, Any, Literal, NoReturn, TypeGuard, cast
from uuid import uuid4

from pydantic import BaseModel, JsonValue, TypeAdapter

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    CallbackOpenedEvent,
    CallbackResolvedEvent,
    CheckpointHistoryEntry,
    ClientToolCallback,
    Event,
    HistoryEntry,
    HistoryEntryAddedEvent,
    HistoryEntryCompletedEvent,
    MessageHistoryEntry,
    NoticeEvent,
    NoticeHistoryEntry,
    Page,
    PageRequest as ApiPageRequest,
    SessionCallback,
    ToolCallHistoryEntry,
    ToolResultHistoryEntry,
    TreeCallback,
    TurnState,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    CallbacksTreeParams,
    CallbacksTreeResponse,
    PluginInfo as ApiPluginInfo,
    PluginInfoParams as ApiPluginInfoParams,
    PluginInfoResponse as ApiPluginInfoResponse,
    SessionHistoryListParams,
    SessionHistoryListResponse,
    SessionReadParams as ApiSessionReadParams,
    SessionReadResponse as ApiSessionReadResponse,
    SessionTurnsListParams as ApiTurnsListParams,
    SessionTurnsListResponse as ApiTurnsListResponse,
)
from mistralai_vibe_local_harness.session_protocol import (
    JsonObject,
    PublicSessionState as HarnessPublicSessionState,
    PublicTurn as HarnessPublicTurn,
    SessionReadParams as HarnessSessionReadParams,
    SessionSnapshot as HarnessSessionSnapshot,
)
from mistralai_vibe_local_harness.vibe._session_api_extensions import (
    AUTHORIZATION_REQUIRED,
    NOTICE,
    SUBAGENT_REGISTERED,
    TOOL_CLASSIFICATION,
    TOOL_GATE,
    StreamBatch,
    VibeExtensionEvent,
    VibeSessionReadResponse,
)
from vibe.app_server._approval_prompts import APPROVAL_SHOWN, ApprovalPrompts
from vibe.app_server._earlier_inputs import EarlierInputs
from vibe.app_server._harness_errors import harness_call
from vibe.app_server._history_pages import (
    HistoryCursor,
    HistoryPage,
    HistoryPageSource,
    StaleHistoryCursor,
    before_cursor,
    encode_cursor,
    resolve_cursor,
)
from vibe.app_server._loop_prompt import SCHEDULED_LOOP_DISPLAY_BLOCK
from vibe.app_server._provided_tools import USER_QUESTION, VIBE_TOOL_GROUP
from vibe.app_server._session_api_commands import (
    SessionApiCommands,
    SessionEventGapError,
)
from vibe.app_server._session_api_follower import SessionApiFeed
from vibe.app_server._session_api_projection import (
    SPAWN_TOOL,
    ApiHistoryProjection,
    ReadProjections,
    may_be_question,
    question_callback_id,
    runtime_notice_data,
)
from vibe.app_server._session_api_session import (
    ApiSessionState,
    AppliedBatch,
    StampedRead,
    context_reading,
    context_size,
    final_answer,
    runtime_turn,
)
from vibe.app_server._session_api_streams import (
    REMEMBERED_EVENT_IDS,
    SessionApiStreams,
    SessionBatch,
    SessionRead,
)
from vibe.app_server._session_api_subagents import (
    RELIST_SECONDS,
    STREAM_RETRY_SECONDS,
    SessionApiSubagents,
)
from vibe.app_server._session_backend_port import (
    SessionBackendError,
    SessionBackendEvent,
    SessionBackendResult,
    SessionEventSubscription,
)
from vibe.app_server._session_data_store import read_session_metadata
from vibe.app_server._session_projection import (
    HISTORY_PAGE_WINDOW,
    ProjectedHistory,
    event_envelope,
    public_turn,
    retrying_event,
    snapshot_event,
    turns_from_history,
    with_app_server_entries,
    with_callbacks_in_history,
)
from vibe.app_server._state import with_requested_history
from vibe.app_server._time import now_ms
from vibe.app_server._tool_approvals import apply_tool_approvals
from vibe.app_server._unified_history_projection import validate_callback_entry
from vibe.app_server._unified_scheduled_loops import unified_session_dir
from vibe.app_server.approvals import ApprovalGate, SessionMode
from vibe.app_server.approvals._rules import ResolverApprovalRules
from vibe.app_server.approvals._tools import ToolMode
from vibe.app_server.approvals.policy import ConversationFacts
from vibe.app_server.approvals.session_api import open_approval
from vibe.app_server.events import HistoryEntryAdded, unchanged_prefix
from vibe.app_server.models import (
    AnsweredCallbackState,
    ApprovalCallbackOutput,
    PublicCallbackEntry,
    PublicEntryGenerationStatus,
    PublicHistoryEntry,
    PublicMessageEntry,
    PublicSession,
    PublicSessionState,
    PublicTurn,
    UserInputCallbackDetail,
    UserInputCallbackOutput,
)
from vibe.app_server.protocol import (
    ProtocolErrorCode,
    SessionCompactParams,
    SessionCompactResponse,
    SessionHistoryListParams as AppHistoryListParams,
    SessionHistoryListResponse as AppHistoryListResponse,
    SessionReadParams,
    SessionReadResponse,
)
from vibe.app_server.smart_approve import smart_approve_policy
from vibe.core.types import SessionMetadata

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.vibe._permissions import (
        PermissionOutcome,
        PermissionResolver,
    )
    from mistralai_vibe_local_harness.vibe.plugins import SessionPluginProjection
    from vibe.app_server._tool_bridge import SessionToolBridge
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
        _ShellTelemetry,
    )

logger = logging.getLogger(__name__)

# A window read keeps the newest entries up to about this many bytes of text
# (at least one entry, with the calls of the results it keeps); older entries
# stay on disk for `history/list`.
WINDOW_MAX_BYTES = 256 * 1024
_WINDOW_FIRST_READ = 8
_WINDOW_GROWTH = 4
_CALL_SEARCH_READS = 2
_FORWARD_RESULT_READS = 6
_CALLBACK_READ_ATTEMPTS = 20
_CHILD_WAKE_TOOLS = frozenset(
    f"{p}.{t}" for p in ("agents", "subagent") for t in ("send_message", "interrupt")
)
CHILD_IDLE_EVICTION_GRACE_S = 5.0


def _missing_classifier_route() -> NoReturn:
    raise RuntimeError("no classifier route adopted for this session")


def _is_scheduled_loop_fire(entry: PublicMessageEntry) -> bool:
    display = entry.user_display_content
    return display is not None and any(
        block.get("type") == SCHEDULED_LOOP_DISPLAY_BLOCK for block in display.content
    )


_CALLBACK_READ_WAIT_SECONDS = 0.05
"""How long a read waits for a callback the Runtime lists but has not published."""

_RETRY_SECONDS = 1.0
_RETRY_MAX_SECONDS = 30.0
_DRAIN_TIMEOUT_SECONDS = 5.0
_PENDING_SUBSCRIBER_MAX_EVENTS = 1024

_HARNESS_TURN: TypeAdapter[HarnessPublicTurn] = TypeAdapter(HarnessPublicTurn)
_SUBAGENTS_RELIST = "vibe.subagents_relist"
"""The app server's own root batch that lists a target Session's subagents
again; it never leaves the app server."""
_COMPACTION_RELEASED = "vibe.compaction_released"
"""The app server's own root batch that wakes the pump once a compaction hold
ends without its terminal update, so the batches it held go out; it never
leaves the app server."""


type _Order = tuple[int, int]
"""An event's place in the client stream: the root's event ID, then 0 for the
event that has it or 1 for an event without one, numbered after it. A flush
barrier takes 2: it waits for both."""


@dataclass(frozen=True, slots=True)
class _FlushBarrier:
    event: asyncio.Event


@dataclass(frozen=True, slots=True)
class _RootInstallOptions:
    feed_mode: Literal["initial", "recover", "widen", "rewind"]
    clear_window: bool = False
    update_translated: bool = False
    ensure_pump: bool = True
    report_unseen: bool = False
    read_seq: int | None = None
    on_ready: Callable[[ApiSessionState], None] | None = None


class _SubscriberQueue:
    """One client subscription's fan-out queue on the session-owned stream.

    Each event is queued with its place among the Host's own events
    (``_Order``), so the two merge in the order they were numbered.
    """

    __slots__ = (
        "_barriers",
        "available",
        "closed",
        "error",
        "first_number",
        "last_number",
        "orders",
        "pending",
        "queue",
    )

    def __init__(self) -> None:
        self.queue: asyncio.Queue[
            SessionBackendEvent | BaseException | _FlushBarrier | None
        ] = asyncio.Queue()
        # The place of each item in ``queue``, in the same order: an event's
        # or a flush barrier's ``_Order``, ``None`` for any other item. The
        # merge reads the next item's place here and takes it only when it
        # sends it.
        self.orders: collections.deque[_Order | None] = collections.deque()
        # Set with each item queued; the merge takes items as they are.
        self.available = asyncio.Event()
        self._barriers: list[asyncio.Event] = []
        self.closed = False
        self.pending = True
        self.error: BaseException | None = None
        # The fan-out numbers of the first and last events it took: it took
        # every one in between, and none after it was closed.
        self.first_number: int | None = None
        self.last_number: int | None = None

    def put(
        self,
        event: SessionBackendEvent,
        number: int | None,
        order: _Order | None = None,
    ) -> bool:
        """Queue ``event`` at ``order`` among the Host's own events; ``number``
        is its fan-out number when fanned out to all subscribers.
        """
        if self.closed:
            return False
        if self.pending and self.queue.qsize() >= _PENDING_SUBSCRIBER_MAX_EVENTS:
            self.close()
            return False
        if number is not None:
            if self.first_number is None:
                self.first_number = number
            self.last_number = number
        self._queue(event, order if order is not None else (event.event_id or 0, 0))
        return True

    async def flush(self, order: _Order) -> None:
        """Wait until the merge sent what was queued here, and the Host's
        events numbered before ``order``.
        """
        if self.closed or self.pending:
            return
        done = asyncio.Event()
        self._barriers.append(done)
        self._queue(_FlushBarrier(done), order)
        try:
            await done.wait()
        finally:
            if done in self._barriers:
                self._barriers.remove(done)

    def _queue(
        self,
        item: SessionBackendEvent | BaseException | _FlushBarrier | None,
        order: _Order | None = None,
    ) -> None:
        self.orders.append(order)
        self.queue.put_nowait(item)
        self.available.set()

    def _release_barriers(self) -> None:
        for barrier in self._barriers:
            barrier.set()
        self._barriers.clear()

    def fail(self, error: BaseException) -> None:
        if not self.closed:
            self.closed = True
            self.error = error
            self._queue(error)
        self._release_barriers()

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._queue(None)
        self._release_barriers()


class _RecordHistoryPages:
    """The Runtime's record, read a page at a time. The record pages by its
    own cursors for the entries before the one at index N: ``offset:N`` on the
    target runtime, ``index:N`` on the local one.
    """

    def __init__(self, path: SessionApiPath) -> None:
        self._path = path

    async def read_page(
        self,
        session_id: str,
        cursor: HistoryCursor | None,
        *,
        epoch: int,
        limit: int,
        byte_cap: int,
        newer_at: bool = True,
    ) -> HistoryPage:
        path = self._path
        prefix = "offset" if path.commands.on_target else "index"
        position = (
            None
            if cursor is None
            else f"{prefix}:{cursor.entry_index + int(cursor.include_anchor)}"
        )
        first = await path._history_page(
            session_id,
            ApiPageRequest(
                limit=min(limit, _WINDOW_FIRST_READ),
                direction="backward",
                cursor=position,
            ),
        )
        page = await path._filled_page(
            session_id, first, limit, byte_cap, keep_lone_results=True
        )
        if position is not None:
            page = await _with_results_of_calls(
                path._history_page, session_id, page, position
            )
        entries = sorted(page.items, key=lambda entry: entry.index, reverse=True)
        newer_created_at = None
        if position is not None and newer_at:
            newer = await path._history_page(
                session_id,
                ApiPageRequest(limit=1, direction="forward", cursor=position),
            )
            newer_created_at = newer.items[0].created_at if newer.items else None
        return HistoryPage(
            entries=entries,
            next_cursor=(
                HistoryCursor(session_id, epoch, entries[-1].index)
                if entries and page.next_cursor is not None
                else None
            ),
            newer_at=newer_created_at,
        )


@dataclass(frozen=True, slots=True)
class ApiHistoryWindow:
    """The root's latest public history entries, and the cursor to older ones."""

    history: list[PublicHistoryEntry]
    history_before_cursor: str | None


@dataclass(slots=True)
class _CompactionHold:
    """One manual compaction's hold on the root stream, until its reply is out.

    The pump keeps the batches that arrive meanwhile. It sends the start of
    the compaction, and what preceded it, at once; the rest goes out after
    the reply, which carries the state they lead to (``prepared``).
    """

    baseline: SessionRead
    visible: PublicSessionState
    running: CheckpointHistoryEntry | None = None
    """The start the clients hold: announced live, or in a snapshot."""
    seeded: CheckpointHistoryEntry | None = None
    """The start the pump applied while no client followed the stream."""
    prepared: PublicSessionState | None = None
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    """The pump settled the terminal update, prepared or not, or never will."""
    released: asyncio.Event = field(default_factory=asyncio.Event)
    delivered: asyncio.Event = field(default_factory=asyncio.Event)
    """The prepared updates went out to the subscribers, or never will."""
    settled: bool = False
    """The reply no longer waits for prepared updates: the pump prepares none."""
    reads_frozen: bool = False
    discovered: CheckpointHistoryEntry | None = None

    def read_state(self, live: PublicSessionState | None) -> PublicSessionState:
        if live is None or self.reads_frozen:
            return self.visible
        return _with_older_history(live, self.visible)

    def freeze_reads(self, live: PublicSessionState | None) -> None:
        """Keep the last public state before translation starts numbering held updates."""
        self.visible = self.read_state(live)
        self.reads_frozen = True

    @property
    def needs_discovery(self) -> bool:
        return (
            not self.reads_frozen and self.running is None and self.discovered is None
        )

    def checkpoint(self, read: ApiSessionReadResponse) -> CheckpointHistoryEntry | None:
        """The between-Turn checkpoint added since this command's baseline."""
        page = read.state.history
        return (
            next((entry for entry in page.items if self.owns(entry)), None)
            if page
            else None
        )

    def owns(self, entry: HistoryEntry) -> TypeGuard[CheckpointHistoryEntry]:
        page = self.baseline[0].state.history
        return (
            isinstance(entry, CheckpointHistoryEntry)
            and entry.checkpoint_kind == "compaction"
            and entry.turn_id is None
            and page is not None
            and all(entry.index > old.index for old in page.items)
        )


@dataclass(slots=True)
class _HeldBatches:
    """The batches one stream instance holds for a compaction reply, in order."""

    owner: _CompactionHold | None = None
    batches: list[SessionBatch] = field(default_factory=list)


@dataclass(slots=True)
class _ChildTelemetry:
    shell: _ShellTelemetry
    recorded: set[str] = field(default_factory=set)
    messages: dict[str, str] = field(default_factory=dict)
    last_message: str | None = None

    def observe_message(self, entry: JsonObject) -> None:
        if entry.get("type") != "message" or entry.get("role") != "user":
            return
        message_id = entry.get("id")
        if not isinstance(message_id, str) or not message_id:
            return
        self.last_message = message_id
        turn_id = entry.get("turnId")
        if isinstance(turn_id, str):
            self.messages[turn_id] = message_id

    def message_id(self, entry: JsonObject) -> str | None:
        turn_id = entry.get("turnId")
        return (
            self.messages.get(turn_id, self.last_message)
            if isinstance(turn_id, str)
            else self.last_message
        )


class SessionApiPath:  # noqa: PLR0904 - every Session API operation of the adapter
    """The Session API side of one root Session's adapter."""

    def __init__(
        self, adapter: UnifiedHarnessBackendAdapter, commands: SessionApiCommands
    ) -> None:
        self._adapter = adapter
        self.commands = commands
        self._init_stream_state()
        self._init_history_state()
        self._init_compaction_state()
        self._init_subagent_state()
        # Set when the approval gate decides approvals; it starts with the first
        # event stream.
        self._approvals = (
            ApprovalPrompts(self._show_approval)
            if commands.approvals is not None
            else None
        )
        self._gate: ApprovalGate | None = None
        self._read_projections = ReadProjections()
        self._earlier_inputs = EarlierInputs(
            lambda: self._adapter.history_generation, byte_cap=WINDOW_MAX_BYTES
        )

    def _init_stream_state(self) -> None:
        self._streams: SessionApiStreams | None = None
        self._closing_streams: set[SessionApiStreams] = set()
        self._stream_waiters: list[asyncio.Future[None]] = []
        self._pump: asyncio.Task[None] | None = None
        self._child_recovery: asyncio.Task[None] | None = None
        self._child_recovery_needed = False
        self._start_lock = asyncio.Lock()
        self._batch_lock = asyncio.Lock()
        self._published_runtime_notices: set[str] = set()
        self._shown_runtime_notice_keys: set[tuple[str, str]] = set()
        self._shown_live_notice_keys: set[tuple[str, str]] = set()
        self._reopen_runtime_notices: tuple[NoticeEvent, ...] = tuple(
            getattr(getattr(self.commands, "_session", None), "reopen_notices", ())
        )
        self._subscriber_lock = asyncio.Lock()
        self._subscribers: list[_SubscriberQueue] = []
        self._pending_subscriber: _SubscriberQueue | None = None
        # Events fanned out so far: each client queue takes them in order.
        self._fanned_out = 0
        self._subscribing = 0
        self._feed: SessionApiFeed | None = None
        self._dispatching_batch = False
        self._closed = False

    def _init_history_state(self) -> None:
        self._states: dict[str, ApiSessionState] = {}
        self._prefetched_children: dict[
            str, tuple[ApiSessionReadResponse, ApiSessionState] | None
        ] = {}
        self._child_telemetry: dict[str, _ChildTelemetry] = {}
        self._children_without_history: set[str] = set()
        self._root_has_older = False
        self._pages: HistoryPageSource = _RecordHistoryPages(self)
        self._last_root_event_id: str | None = None
        # The root's published API event IDs, oldest first, each with the
        # number of the first root batch begun after it was published.
        self._root_observed: dict[str, int] = {}
        # The client event ID each root batch began numbering its events at, by
        # its number (``_published_cursor``).
        self._root_batch_starts: dict[int, int] = {}
        self._root_batches = 0
        self._stream_read_seq = 0
        self._installed_read_seq = 0
        self._rewind_resets: set[asyncio.Task[bool]] = set()
        self._rewind_reset_for_adapter: asyncio.Future[bool] | None = None
        self._rewind_reset_for_follower: asyncio.Future[bool] | None = None
        self._last_replaced_root_cursor: str | None = None
        self._pending_reset = False
        self._client_window_anchor: tuple[str, bool] | None = None
        self._last_context: tuple[JsonObject | None, bool, int | None] | None = None
        self._event_floor_raised = False
        # The root's last live history with its MCP app routes linked, and
        # the projection it came from: an update links only what changed.
        self._linked: tuple[ApiHistoryProjection | None, list[PublicHistoryEntry]] = (
            None,
            [],
        )
        self._linked_tool_approvals = 0
        # Whether a root question was resolved since the last live update: the
        # client then holds the resolution's copy, which the next update links.
        self._question_resolved = False

    def _init_compaction_state(self) -> None:
        # A manual compaction's hold while its reply is on its way: the pump
        # keeps the stream's batches, and reads show only what was published.
        self._hold: _CompactionHold | None = None
        # Serializes taking a compaction's baseline with abandoning its reply.
        self._attachment = asyncio.Lock()
        # A hold whose updates the pump numbered for the reply, until they
        # went out: a subscriber's snapshot waits, as would anything else
        # fanned out meanwhile (``_unsent_events``), behind them.
        self._unsent: _CompactionHold | None = None
        self._unsent_events: list[SessionBackendEvent] = []
        self._held_batches: _HeldBatches | None = None
        # Reads waiting for their bookmark to be published, by API event ID.
        # Each gets the client event ID current when that event went out, or
        # the state a compaction hold shows if one went up first.
        self._pending_reads: dict[
            str, list[asyncio.Future[int | PublicSessionState]]
        ] = {}

    def _init_subagent_state(self) -> None:
        # A target Session's spawn whose subagents could not be listed yet:
        # the next root batch lists them again, or ``_relist_later``'s batch
        # when no root batch comes first.
        self._spawn_unlisted = False
        self._relist: asyncio.TimerHandle | None = None
        self._relist_delay = STREAM_RETRY_SECONDS
        # The failure last logged for each Session listing or following
        # failed for, until a list and its follows succeed.
        self._relist_failures: dict[str, str] = {}
        self._subagents: SessionApiSubagents | None = None
        # Each subagent's ``meta.json``, as ``_read_child_metadata`` last read it.
        self._child_metadata: dict[str, SessionMetadata | None] = {}
        self._pending_wake_children: set[str] = set()
        self._child_eviction_tasks: dict[str, asyncio.Task[None]] = {}

    async def subagents(self) -> SessionApiSubagents:
        """The waits and stops of the root's subagents, through the Session API."""
        commands = self.commands
        await commands.ensure_open()
        if self._subagents is None:
            self._subagents = SessionApiSubagents(
                commands.transport, self._adapter.session_id, refusals=commands.refusals
            )
        return self._subagents

    async def read(self, params: SessionReadParams) -> SessionReadResponse:
        """Read the root Session through the Session API.

        While events are followed, the reply waits until the stream published
        the read's bookmark, so its ``event_id`` covers every update the read
        includes. The cursor follows the first page, whose state the reply
        carries: older pages read after it leave it where it was, however far
        the stream moved on meanwhile.
        """
        adapter = self._adapter
        await self.commands.ensure_open()
        if not self._event_floor_raised:
            await self._raise_event_floor()
        if (visible := await self._visible_progress()) is not None:
            return self._progress_read(visible, params)
        install_before = self._installed_read_seq
        following: asyncio.Task[int | PublicSessionState] | None = None

        def follow(first: ApiSessionReadResponse) -> None:
            nonlocal following
            # Started eagerly: the bookmark is checked, or its waiter set,
            # before any stream batch published after the first page.
            following = asyncio.eager_task_factory(
                asyncio.get_running_loop(),
                self._read_cursor(
                    first.last_event_id,
                    target_seq=self._next_read_seq(),
                    install_before=install_before,
                ),
            )

        try:
            read, extensions = await self._read(
                adapter.session_id, params.history_limit, on_first_page=follow
            )
            if (visible := await self._visible_progress()) is not None:
                return self._progress_read(visible, params)
            assert following is not None
            cursor = await following
        finally:
            if following is not None:
                following.cancel()
        if isinstance(cursor, PublicSessionState):
            visible = await self._visible_progress()
            return self._progress_read(
                visible if visible is not None else cursor, params
            )
        state = await self._state_from_read((read, extensions))
        response = self._read_response(state, read, event_id=cursor)
        return response.model_copy(
            update={"state": adapter._state_with_child_summaries(response.state)}
        )

    async def _visible_progress(self) -> PublicSessionState | None:
        """The projection shared by reads and pages until the compact reply goes out."""
        adapter = self._adapter
        while (hold := self._hold) is not None:
            if self._client_translates():
                return hold.read_state(adapter._translated_state)
            if not hold.needs_discovery:
                return hold.visible
            # Nobody consumes the start event. Discover the actual running entry,
            # without adopting other runtime changes or inventing a cursor.
            page = await self._history_page(
                adapter.session_id,
                ApiPageRequest(limit=HISTORY_PAGE_WINDOW, direction="backward"),
            )
            if self._hold is not hold or self._client_translates():
                continue
            if hold.needs_discovery:
                for entry in page.items:
                    if hold.owns(entry) and entry.generation_status == "generating":
                        projection = ApiHistoryProjection(
                            adapter.session_id,
                            adapter._session_display_roots(),
                            inputs_from_history=self.commands.on_target,
                            earlier_inputs=self._earlier_inputs,
                        )
                        (running,) = projection.reset([entry])
                        hold.visible = hold.visible.model_copy(
                            update={"history": [*(hold.visible.history or []), running]}
                        )
                        hold.discovered = entry
                        break
            return hold.visible
        return None

    async def _state_from_read(self, read: SessionRead) -> ApiSessionState:
        """A new root state from ``read``, with the followed context reading."""
        adapter = self._adapter
        context_usage, reading_kept, reading_position = self._followed_context_usage()
        state = ApiSessionState(
            adapter.session_id,
            adapter._session_display_roots(),
            context_usage=context_usage,
            reading_kept=reading_kept,
            reading_position=reading_position,
            approvals=self._approvals,
            inputs_from_history=self.commands.on_target,
            earlier_inputs=self._earlier_inputs,
            read_projections=self._read_projections,
        )
        await asyncio.to_thread(state.reset, *read)
        return state

    @staticmethod
    def _progress_read(
        visible: PublicSessionState, params: SessionReadParams
    ) -> SessionReadResponse:
        state = with_requested_history(with_callbacks_in_history(visible), params)
        return SessionReadResponse(state=state, last_event_id=state.event_id)

    async def ensure_following(
        self,
        *,
        history_limit: int | None = None,
        on_ready: Callable[[ApiSessionState], None] | None = None,
        for_subscriber: bool = False,
    ) -> ApiSessionState | None:
        """Ensure the session's single root stream and state are running."""
        adapter = self._adapter
        async with self._start_lock:
            if self._closed:
                return None
            existing = self._states.get(adapter.session_id)
            if self._streams is not None and existing is not None:
                if on_ready is None:
                    return existing
                async with self._batch_lock:
                    if self._closed:
                        return None
                    current = self._states.get(adapter.session_id)
                    if self._streams is not None and current is not None:
                        on_ready(current)
                        return current
            await self.commands.ensure_open()
            read_seq = self._next_read_seq()
            read, extensions = await self._read(
                adapter.session_id, max(history_limit or 0, HISTORY_PAGE_WINDOW)
            )
            had_existing = adapter.session_id in self._states
            return await self._install_root_stream_locked(
                read,
                extensions,
                feed_mode="recover" if had_existing else "initial",
                clear_window=False,
                update_translated=False,
                ensure_pump=True,
                read_seq=read_seq,
                on_ready=on_ready,
                for_subscriber=for_subscriber,
            )

    def _ensure_pump_started(self) -> None:
        if self._closed:
            return
        if self._pump is None or self._pump.done():
            self._pump = asyncio.create_task(
                self._pump_stream(), name=f"session-api-pump-{self._adapter.session_id}"
            )

    def attach_tool_bridge(self, bridge: SessionToolBridge) -> None:
        """Register ``bridge`` without blocking open; seed now or on first install."""
        if self._closed:
            return
        streams = self._streams
        if streams is not None:
            for session_id, state in list(self._states.items()):
                bridge.found_open(session_id, state.open_callbacks())
            if not streams.follow_children:
                streams.configure_children(
                    follow=True, include_history=streams.include_child_history
                )
                self._schedule_child_recovery()
            return
        self._ensure_pump_started()

    async def _prepare_stream_children(
        self, streams: SessionApiStreams
    ) -> list[tuple[str, ApiSessionState, tuple[SessionCallback, ...], bool]]:
        adapter = self._adapter
        prepared: list[
            tuple[str, ApiSessionState, tuple[SessionCallback, ...], bool]
        ] = []
        for child_id, (
            child_read,
            child_extensions,
        ) in streams.take_child_reads().items():
            await adapter._event_id_ceilings.load(child_id)
            child_state = await self._prepare_child_state(
                child_id, child_read, child_extensions
            )
            streams.mark_baseline(child_id, child_read.last_event_id)
            prepared.append((
                child_id,
                child_state,
                tuple(child_read.state.active_callbacks),
                child_read.state.history is not None,
            ))
        return prepared

    async def _drain_before_reset(self, target_event_id: str) -> bool:
        streams = self._streams
        if streams is None or self._closed or self._pump is None or self._pump.done():
            return False
        root_id = self._adapter.session_id
        if streams.is_observed(root_id, target_event_id):
            return True
        try:
            await asyncio.wait_for(
                streams.wait_observed(root_id, target_event_id),
                timeout=_DRAIN_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            return False
        return streams.is_observed(root_id, target_event_id)

    def _next_read_seq(self) -> int:
        self._stream_read_seq += 1
        return self._stream_read_seq

    def _record_root_observed(self, event_ids: Sequence[str]) -> None:
        for event_id in event_ids:
            self._root_observed.setdefault(event_id, self._root_batches)
        while len(self._root_observed) > REMEMBERED_EVENT_IDS:
            del self._root_observed[next(iter(self._root_observed))]
        oldest = next(iter(self._root_observed.values()), self._root_batches)
        while self._root_batch_starts and next(iter(self._root_batch_starts)) < oldest:
            del self._root_batch_starts[next(iter(self._root_batch_starts))]

    def _begin_root_batch(self, session_batch: SessionBatch) -> None:
        """Note the client event ID a root batch starts numbering its events at.

        Called before any of them is numbered. The events the batch drops
        precede it, as `_acknowledge_dropped` says.
        """
        if session_batch.session_id != self._adapter.session_id:
            return
        number = self._root_batches
        self._root_batches += 1
        self._root_batch_starts[number] = self._adapter._event_id
        for event_id in session_batch.batch.dropped_event_ids:
            self._root_observed.setdefault(event_id, number)
        while len(self._root_batch_starts) > REMEMBERED_EVENT_IDS:
            del self._root_batch_starts[next(iter(self._root_batch_starts))]

    def _published_cursor(self, event_id: str) -> int:
        """The client event ID a read whose bookmark is the published root
        event ``event_id`` replies with.

        The ID the first root batch begun after it started numbering at, while
        that batch is processed or once it was: the read's state predates that
        batch, and shows the adapter's own events numbered before it (a
        compaction or rewind reset, notices). The current ID while none has
        begun, or once the event is forgotten.
        """
        current = self._adapter._event_id
        batch = self._root_observed.get(event_id)
        if batch is None:
            return current
        return self._root_batch_starts.get(batch, current)

    @staticmethod
    def _observed_through(
        pre_read_observed: Sequence[str], bookmark: str
    ) -> tuple[str, ...]:
        for index, event_id in enumerate(pre_read_observed):
            if event_id == bookmark:
                return tuple(pre_read_observed[: index + 1])
        return tuple(pre_read_observed)

    def _wake_stream_waiters(self) -> None:
        waiters, self._stream_waiters = self._stream_waiters, []
        for waiter in waiters:
            if not waiter.done():
                waiter.set_result(None)

    async def _wait_stream_change(self) -> None:
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._stream_waiters.append(waiter)
        try:
            await waiter
        finally:
            if waiter in self._stream_waiters:
                self._stream_waiters.remove(waiter)

    async def _wait_observed_current(
        self,
        event_id: str,
        *,
        target_seq: int | None = None,
        install_before: int | None = None,
    ) -> bool:
        root_id = self._adapter.session_id
        while not self._closed:
            if (
                (target_seq is not None and self._installed_read_seq > target_seq)
                or self._pump is None
                or self._pump.done()
                # The pump publishes nothing more until the compaction reply.
                or self._hold is not None
            ):
                return True
            if (
                install_before is not None
                and self._installed_read_seq != install_before
            ):
                return False
            streams = self._streams
            if streams is None or streams.is_observed(root_id, event_id):
                return True
            await streams.wait_observed(root_id, event_id)
            if streams.is_observed(root_id, event_id) or self._streams is None:
                return True
            if self._streams is not streams:
                continue
            if self._pump is not None and not self._pump.done() and not self._closed:
                await self._wait_stream_change()
        return True

    async def _wait_for_latest_root_event(self) -> None:
        root_id = self._adapter.session_id
        while not self._closed:
            if (
                self._pump is None
                or self._pump.done()
                or self._streams is None
                # The latest event may be one the pump holds for a compaction
                # reply: what it published so far is as current as it gets.
                or self._hold is not None
            ):
                return
            install_before = self._installed_read_seq
            _, extensions = await self.commands.transport.read_with_extensions(
                ApiSessionReadParams(session_id=root_id)
            )
            target_seq = self._next_read_seq()
            if await self._wait_observed_current(
                extensions.last_event_id,
                target_seq=target_seq,
                install_before=install_before,
            ):
                return

    def _notify_installed_root_locked(
        self,
        state: ApiSessionState,
        read: ApiSessionReadResponse,
        child_callbacks: list[tuple[str, tuple[SessionCallback, ...]]],
        *,
        feed_mode: Literal["initial", "recover", "widen", "rewind"],
        report_unseen: bool,
        unseen_after_id: str | None,
        update_translated: bool,
    ) -> None:
        adapter = self._adapter
        bridge = adapter._tool_bridge
        if bridge is not None:
            if feed_mode in {"initial", "recover"}:
                bridge.found_open(adapter.session_id, read.state.active_callbacks)
                for child_id, callbacks in child_callbacks:
                    bridge.found_open(child_id, callbacks)
            else:
                for callback in read.state.active_callbacks:
                    bridge.opened(adapter.session_id, callback)
                for child_id, callbacks in child_callbacks:
                    for callback in callbacks:
                        bridge.opened(child_id, callback)
        if self._feed is not None:
            if feed_mode == "recover":
                self._feed.on_path_recovered(state)
            elif feed_mode == "widen":
                self._feed.on_path_state_reset(
                    state,
                    keep_reported=True,
                    report_unseen=report_unseen,
                    unseen_after_id=unseen_after_id,
                )
            elif feed_mode == "rewind":
                self._feed.on_path_state_reset(
                    state, keep_reported=True, report_unseen=report_unseen
                )
        if update_translated:
            self._update_translated_from_read_locked(state, read)

    def _needs_full_children(self) -> bool:
        return self._has_client_consumers() or self._subscribing > 0

    def _desired_child_settings(
        self, *, for_subscriber: bool = False
    ) -> tuple[bool, bool]:
        if for_subscriber or self._needs_full_children():
            return True, True
        if self._adapter._tool_bridge is not None or self._gate is not None:
            return True, False
        return False, False

    def _new_streams_with_error_hook(
        self, *, for_subscriber: bool = False
    ) -> tuple[SessionApiStreams, Callable[[], bool]]:
        child_error = False
        streams_ref: list[SessionApiStreams] = []

        def on_child_error() -> None:
            nonlocal child_error
            child_error = True
            if streams_ref and self._streams is streams_ref[0]:
                self._schedule_child_recovery()

        follow_children, include_child_history = self._desired_child_settings(
            for_subscriber=for_subscriber
        )
        streams = SessionApiStreams(
            self.commands.transport,
            follow_children=follow_children,
            include_child_history=include_child_history,
            on_child_error=on_child_error,
            on_listed=self._adapter._observe_listed_children,
            on_skipped=getattr(self._adapter, "_observe_skipped_children", None),
            has_pending_child_work=self._has_pending_child_work,
        )
        streams_ref.append(streams)
        return streams, lambda: child_error

    def _reconcile_child_settings_locked(self, streams: SessionApiStreams) -> bool:
        has_consumers = self._needs_full_children()
        need_children = (
            self._adapter._tool_bridge is not None
            or self._gate is not None
            or has_consumers
        )
        if need_children and not streams.follow_children:
            streams.configure_children(
                follow=True,
                include_history=streams.include_child_history or has_consumers,
            )
            return True
        if has_consumers and not streams.include_child_history:
            streams.configure_children(follow=True, include_history=True)
        return False

    def _commit_root_install_locked(
        self,
        *,
        state: ApiSessionState,
        created_state: bool,
        read: ApiSessionReadResponse,
        extensions: VibeSessionReadResponse,
        new_streams: SessionApiStreams,
        prepared_children: list[
            tuple[str, ApiSessionState, tuple[SessionCallback, ...], bool]
        ],
        options: _RootInstallOptions,
        had_child_error: bool,
    ) -> SessionApiStreams | None:
        adapter = self._adapter
        unseen_after_id = (
            state.history[-1].id
            if options.feed_mode == "widen" and state.history
            else None
        )
        carried = self._observed_through(tuple(self._root_observed), read.last_event_id)
        if carried:
            new_streams.observed(adapter.session_id, carried)
        new_streams.mark_baseline(adapter.session_id, read.last_event_id)
        self._last_replaced_root_cursor = self._last_root_event_id
        if not created_state:
            state.reset(read, extensions)
        self._states = {adapter.session_id: state}
        self._children_without_history.clear()
        child_callbacks: list[tuple[str, tuple[SessionCallback, ...]]] = []
        for child_id, child_state, callbacks, has_history in prepared_children:
            prev = self._commit_child_state_locked(
                child_id, child_state, has_history=has_history
            )
            adapter._absorb_unloaded_child_usage(child_id, prev)
            if not has_history:
                self._children_without_history.add(child_id)
            child_callbacks.append((child_id, callbacks))
        deferred_children_now_needed = self._reconcile_child_settings_locked(
            new_streams
        )
        self._root_has_older = (
            read.state.history is not None
            and read.state.history.next_cursor is not None
        )
        self._last_root_event_id = read.last_event_id
        self._record_root_observed([read.last_event_id])
        if options.read_seq is not None:
            self._installed_read_seq = max(self._installed_read_seq, options.read_seq)
        self._pending_reset = False
        if options.clear_window:
            self._client_window_anchor = None
        self._notify_installed_root_locked(
            state,
            read,
            child_callbacks,
            feed_mode=options.feed_mode,
            report_unseen=options.report_unseen,
            unseen_after_id=unseen_after_id,
            update_translated=options.update_translated,
        )
        if options.on_ready is not None:
            options.on_ready(state)
        old_streams, self._streams = self._streams, new_streams
        if old_streams is not None:
            self._closing_streams.add(old_streams)
        self._resync_child_evictions_locked()
        if old_streams is not None or options.feed_mode == "recover":
            self._resolve_reads(list(self._pending_reads))
            self._stream_lost_for_hold()
        if (
            had_child_error
            or deferred_children_now_needed
            or bool(self._pending_wake_children)
            or (old_streams is None and self._child_recovery_needed)
        ):
            self._schedule_child_recovery()
        if options.ensure_pump:
            self._ensure_pump_started()
        self._wake_stream_waiters()
        return old_streams

    async def _install_root_stream_locked(
        self,
        read: ApiSessionReadResponse,
        extensions: VibeSessionReadResponse,
        *,
        feed_mode: Literal["initial", "recover", "widen", "rewind"],
        clear_window: bool,
        update_translated: bool,
        ensure_pump: bool,
        report_unseen: bool = False,
        read_seq: int | None = None,
        on_ready: Callable[[ApiSessionState], None] | None = None,
        for_subscriber: bool = False,
    ) -> ApiSessionState | None:
        """Start a fresh ``SessionApiStreams`` at ``read.last_event_id`` and install it.

        Caller holds ``self._start_lock``.
        """
        adapter = self._adapter
        if self._closed:
            return None
        state = self._states.get(adapter.session_id)
        created_state = state is None
        if state is None:
            context_usage, reading_kept, reading_position = (
                self._followed_context_usage()
            )
            state = ApiSessionState(
                adapter.session_id,
                adapter._session_display_roots(),
                context_usage=context_usage,
                reading_kept=reading_kept,
                reading_position=reading_position,
                approvals=self._approvals,
                inputs_from_history=self.commands.on_target,
                earlier_inputs=self._earlier_inputs,
                read_projections=self._read_projections,
            )
            await asyncio.to_thread(state.reset, read, extensions)
            adapter._seed_process_effects(
                adapter.session_id, state.background_processes()
            )
        new_streams, had_child_error = self._new_streams_with_error_hook(
            for_subscriber=for_subscriber
        )
        old_streams: SessionApiStreams | None = None
        closed_mid_install = False
        options = _RootInstallOptions(
            feed_mode=feed_mode,
            clear_window=clear_window,
            update_translated=update_translated,
            ensure_pump=ensure_pump,
            report_unseen=report_unseen,
            read_seq=read_seq,
            on_ready=on_ready,
        )
        try:
            await new_streams.start(read.last_event_id)
            prepared_children = await self._prepare_stream_children(new_streams)
            async with self._batch_lock:
                if self._closed:
                    closed_mid_install = True
                else:
                    old_streams = self._commit_root_install_locked(
                        state=state,
                        created_state=created_state,
                        read=read,
                        extensions=extensions,
                        new_streams=new_streams,
                        prepared_children=prepared_children,
                        options=options,
                        had_child_error=had_child_error(),
                    )
        except BaseException:
            await self._close_streams_instance(new_streams)
            raise
        if closed_mid_install:
            await self._close_streams_instance(new_streams)
            return None
        if old_streams is not None:
            await self._close_streams_instance(old_streams)
        if not self._closed:
            await self._attach_gate()
        return state

    async def _widen_root_history(
        self, history_limit: int, current_state: ApiSessionState | None
    ) -> None:
        if (
            current_state is None
            or self._root_window_holds(current_state, history_limit)
            or self._closed
            or self._holds_stream()
        ):
            return
        adapter = self._adapter
        catch_up_cursor: str | None = None
        async with self._start_lock:
            state = self._states.get(adapter.session_id)
            if (
                state is None
                or self._root_window_holds(state, history_limit)
                or self._closed
                or self._holds_stream()
            ):
                return
            read_seq = self._next_read_seq()
            read, extensions = await self._read(adapter.session_id, history_limit)
            caught_up = await self._drain_before_reset(read.last_event_id)
            if (
                caught_up
                and self._streams is not None
                and self._last_root_event_id == read.last_event_id
            ):
                async with self._batch_lock:
                    live_state = self._states.get(adapter.session_id)
                    if (
                        not self._closed
                        and live_state is not None
                        and self._streams is not None
                        and self._last_root_event_id == read.last_event_id
                    ):
                        live_state.reset(read, extensions)
                        self._root_has_older = (
                            read.state.history is not None
                            and read.state.history.next_cursor is not None
                        )
                        self._installed_read_seq = max(
                            self._installed_read_seq, read_seq
                        )
                        if self._feed is not None:
                            self._feed.on_path_state_reset(
                                live_state, keep_reported=True, report_unseen=False
                            )
                        return
            await self._install_root_stream_locked(
                read,
                extensions,
                feed_mode="widen",
                clear_window=False,
                update_translated=False,
                ensure_pump=True,
                report_unseen=not caught_up,
                read_seq=read_seq,
                for_subscriber=True,
            )
            prev_cursor = self._last_replaced_root_cursor
            if (
                caught_up
                and prev_cursor is not None
                and prev_cursor != read.last_event_id
            ):
                catch_up_cursor = prev_cursor
        if catch_up_cursor is not None and not self._closed:
            await self._drain_before_reset(catch_up_cursor)

    async def _unbounded_state(self, history_limit: int) -> PublicSessionState:
        """The root's latest ``history_limit`` entries, whatever their size."""
        adapter = self._adapter
        read, extensions = await self._read(
            adapter.session_id, history_limit, max_bytes=None
        )
        state = ApiSessionState(
            adapter.session_id,
            adapter._session_display_roots(),
            approvals=self._approvals,
            inputs_from_history=self.commands.on_target,
            earlier_inputs=self._earlier_inputs,
            read_projections=self._read_projections,
        )
        await asyncio.to_thread(state.reset, read, extensions)
        return self._read_response(state, read, history_limit=history_limit).state

    def _root_window_holds(self, state: ApiSessionState, history_limit: int) -> bool:
        """Whether a wider read would bring nothing: the window holds the
        limit, the whole history, or ``WINDOW_MAX_BYTES`` of entries.
        """
        return (
            history_limit <= len(state.history)
            or not self._root_has_older
            or _window_full(state.history)
        )

    def _holds_stream(self) -> bool:
        """Whether a compaction hold keeps the root stream's batches: a stream
        installed from a new read would drop them, and show the outcome early.
        """
        return self._hold is not None or self._unsent is not None

    def _runtime_notice_events(
        self,
        notices: Sequence[NoticeHistoryEntry | NoticeEvent],
        *,
        model_changed: bool = False,
        compacted: bool = False,
    ) -> list[SessionBackendEvent]:
        if model_changed:
            self._shown_runtime_notice_keys.clear()
            self._shown_live_notice_keys.clear()
            self._reopen_runtime_notices = ()
        elif compacted:
            self._reopen_runtime_notices = tuple(
                n
                for n in self._reopen_runtime_notices
                if (d := runtime_notice_data(n)) is None
                or d["code"] != "images_replaced"
            )
        events: list[SessionBackendEvent] = []
        ordered = sorted(notices, key=lambda n: isinstance(n, NoticeEvent))
        for notice in ordered:
            is_entry = isinstance(notice, NoticeHistoryEntry)
            if is_entry and notice.id in self._published_runtime_notices:
                continue
            data = runtime_notice_data(notice)
            if data is None:
                continue
            key = (str(data["code"]), str(data["message"]))
            if is_entry:
                self._published_runtime_notices.add(notice.id)
                if key in self._shown_live_notice_keys:
                    self._shown_live_notice_keys.discard(key)
                    continue
            elif key in self._shown_runtime_notice_keys:
                continue
            else:
                self._shown_live_notice_keys.add(key)
            self._shown_runtime_notice_keys.add(key)
            events.append(self._adapter._notice_event(data))
        return events

    def _enqueue_runtime_notices(
        self, subscriber: _SubscriberQueue, state: ApiSessionState
    ) -> None:
        """Queue stored target runtime notices for ``subscriber``."""
        events: list[SessionBackendEvent] = []
        seen_keys: set[tuple[str, str]] = set()
        for entry in (*state.runtime_notices, *self._reopen_runtime_notices):
            data = runtime_notice_data(entry)
            if data is None:
                continue
            key = (str(data["code"]), str(data["message"]))
            if isinstance(entry, NoticeHistoryEntry):
                self._published_runtime_notices.add(entry.id)
                self._shown_live_notice_keys.discard(key)
            if data["code"] == "images_replaced" and getattr(
                self._adapter, "_image_input", False
            ):
                continue
            if key in seen_keys:
                continue
            seen_keys.add(key)
            self._shown_runtime_notice_keys.add(key)
            events.append(self._adapter._notice_event(data))
        if not events:
            return
        # Startup notices already sit on the host queue at ``(event id, 1)``.
        order = (self._adapter._event_id, 2)
        for event in events:
            if not subscriber.put(event, None, order):
                break

    def _build_subscribe_snapshot_locked(
        self, state: ApiSessionState, history_limit: int
    ) -> SessionReadResponse:
        adapter = self._adapter
        adapter._publish_startup_notices()
        runtime = self._runtime_state(state)
        adapter._seed_tool_telemetry(runtime)
        adapter._seed_artifact_effects(runtime)
        snapshot = self._read_response(
            state, has_older=self._root_has_older, history_limit=history_limit
        )
        adapter._seed_stats(snapshot.state)
        adapter._track_context_tokens(snapshot.state)
        adapter._hold_open_callbacks(
            raw
            for open_state in self._states.values()
            for raw in open_state.open_callback_entries()
        )
        for child_id, child_state in self._states.items():
            if child_id != adapter.session_id:
                adapter._child_states[child_id] = self._child_public_state(child_state)
        return snapshot.model_copy(
            update={"state": adapter._state_with_child_summaries(snapshot.state)}
        )

    async def _upgrade_children_for_subscriber(self, history_limit: int) -> None:
        adapter = self._adapter
        async with self._start_lock:
            if self._closed or self._streams is None:
                return
            streams = self._streams
            if not streams.follow_children:
                streams.configure_children(follow=True, include_history=True)
                try:
                    outcome = await self._recover_children_once(streams)
                except BaseException:
                    if not self._closed and self._streams is streams:
                        self._schedule_child_recovery()
                    raise
                if outcome == "retry" and not self._closed and self._streams is streams:
                    self._schedule_child_recovery()
            if self._closed or self._streams is None:
                return
            if not self._children_without_history:
                if not self._streams.include_child_history:
                    self._streams.configure_children(follow=True, include_history=True)
                return
            if self._holds_stream():
                # Their history waits for a later subscription, after the reply.
                return
            current_root = self._states.get(adapter.session_id)
            current_len = len(current_root.history) if current_root is not None else 0
            limit = max(history_limit, current_len, HISTORY_PAGE_WINDOW)
            max_bytes: int | None = WINDOW_MAX_BYTES
            held_window = False
            if current_root is not None and _window_full(current_root.history):
                # Read back the window the root holds, neither wider nor narrower.
                limit = _counted_entries(current_root.history_projection.held_entries)
                max_bytes = None
                held_window = True
            read_seq = self._next_read_seq()
            read, extensions = await self._read(
                adapter.session_id, limit, max_bytes, drop_lone_results=held_window
            )
            caught_up = await self._drain_before_reset(read.last_event_id)
            await self._install_root_stream_locked(
                read,
                extensions,
                feed_mode="widen",
                clear_window=False,
                update_translated=False,
                ensure_pump=True,
                report_unseen=not caught_up,
                read_seq=read_seq,
                for_subscriber=True,
            )

    async def subscribe(self, params: SessionReadParams) -> SessionEventSubscription:
        """Attach a client subscription to the session's single root stream.

        The starting state comes from the session-owned root state synchronized
        to the Runtime's latest event, and live events fan out from the single
        background pump.
        """
        adapter = self._adapter
        self._subscribing += 1
        try:
            # A prepared compaction reply's updates are numbered but not sent:
            # a snapshot now would hold them, and the subscriber get them again.
            while (unsent := self._unsent) is not None:
                await unsent.delivered.wait()
            state = await self.ensure_following(
                history_limit=params.history_limit, for_subscriber=True
            )
            await self._upgrade_children_for_subscriber(params.history_limit)
            await self._raise_event_floor()
            await self._start_gate()
            await self._wait_for_latest_root_event()
            await self._widen_root_history(
                params.history_limit, self._states.get(adapter.session_id) or state
            )
            if self._children_without_history:
                await self._upgrade_children_for_subscriber(params.history_limit)
            fallback_state = self._states.get(adapter.session_id) or state
            if fallback_state is None:
                read, extensions = await self._read(
                    adapter.session_id, params.history_limit
                )
                fallback_state = ApiSessionState(
                    adapter.session_id,
                    adapter._session_display_roots(),
                    approvals=self._approvals,
                    inputs_from_history=self.commands.on_target,
                    earlier_inputs=self._earlier_inputs,
                    read_projections=self._read_projections,
                )
                await asyncio.to_thread(fallback_state.reset, read, extensions)
            # The snapshot lists each subagent with its saved metadata.
            await self._read_child_metadata([
                child_id for child_id in self._states if child_id != adapter.session_id
            ])
            if adapter._goal_clock.turns or adapter._goal.store.accounting.turns:
                async with self._batch_lock:
                    pre_state = self._states.get(adapter.session_id) or fallback_state
                    pre_snapshot = self._build_subscribe_snapshot_locked(
                        pre_state, params.history_limit
                    )
                    window_full = self._root_has_older and _window_full(
                        pre_state.history
                    )
                settled = pre_snapshot.state
                if window_full and adapter._goal_turns_to_settle(settled):
                    # A goal turn is charged its tool calls: count them all.
                    settled = await self._unbounded_state(params.history_limit)
                await adapter._settle_goal_turns_on_attach(settled)
            while True:
                async with self._batch_lock:
                    if (unsent := self._unsent) is None:
                        snapshot, subscriber = self._attach_subscriber_locked(
                            fallback_state, params.history_limit
                        )
                        break
                await unsent.delivered.wait()
        finally:
            self._subscribing -= 1
        return SessionEventSubscription(
            snapshot=snapshot, events=self._client_events(subscriber)
        )

    def _attach_subscriber_locked(
        self, fallback_state: ApiSessionState, history_limit: int
    ) -> tuple[SessionReadResponse, _SubscriberQueue]:
        """The subscriber's snapshot and queue, registered as the pending one."""
        adapter = self._adapter
        active_state = self._states.get(adapter.session_id) or fallback_state
        snapshot = self._build_subscribe_snapshot_locked(active_state, history_limit)
        anchor = _window_anchor(active_state.history, history_limit)
        existing_translated = adapter._translated_state
        if (
            not self._subscribers
            or existing_translated is None
            or len(snapshot.state.history or ())
            >= len(existing_translated.history or ())
        ):
            adapter._translated_state = snapshot.state
            self._client_window_anchor = anchor
        if (hold := self._hold) is not None:
            # The snapshot holds the start the pump applied, if any: from now
            # on it is what the client was told.
            if hold.running is None:
                hold.running = hold.seeded
            hold.visible = _with_older_history(snapshot.state, hold.visible)
        subscriber = _SubscriberQueue()
        if self._pending_subscriber is not None:
            self._pending_subscriber.close()
        if self._closed:
            subscriber.close()
        else:
            self._pending_subscriber = subscriber
            if self.commands.on_target:
                self._enqueue_runtime_notices(subscriber, active_state)
        return snapshot, subscriber

    async def read_open_callbacks(self) -> list[PublicCallbackEntry]:
        """The callbacks open in the root Session and its subagents.

        ``callbacks/tree`` says which callbacks the Runtime holds open; each
        Session's state gives the details only its stream carries. A callback
        the stream of a followed Session has not brought yet is left out: the
        stream sends it to the client once it does. A subagent the stream does
        not follow yet is read for its details.
        """
        adapter = self._adapter
        await self.commands.ensure_open()
        tree = await self.commands.transport.request(
            "app_server/session/callbacks/tree",
            CallbacksTreeParams(session_id=adapter.session_id),
            CallbacksTreeResponse,
        )
        # Without a stream, no state follows the Runtime: read every Session.
        states = dict(self._states) if adapter._events_subscribed else {}
        callbacks: list[PublicCallbackEntry] = []
        for item in tree.callbacks:
            # The tool bridge answers these, but for the root's questions to
            # the user; a client is never sent one.
            if item.callback.kind == "client_tool" and not (
                item.session_id == adapter.session_id
                and item.callback.name == USER_QUESTION
            ):
                continue
            state = states.get(item.session_id)
            if state is None:
                try:
                    state = await self._read_state_with(item)
                except Exception:
                    if item.session_id == adapter.session_id:
                        raise
                    # A subagent that stopped since the tree read has no callbacks.
                    logger.warning(
                        "Could not read subagent %s for its open callbacks",
                        item.session_id,
                        exc_info=True,
                    )
                    continue
                states[item.session_id] = state
            raw = state.open_callback_entry(item.callback)
            if raw is None:
                continue
            callback = validate_callback_entry(raw)
            if callback is None:
                adapter.release_unreadable_callback(raw)
            else:
                callbacks.append(adapter._decorate_client_approval(callback))
        return callbacks

    async def question_api_id(self, session_id: str, callback_id: str) -> str | None:
        """The API callback ID of the root's question clients know as ``callback_id``.

        Taken from the followed state, which keeps settled questions too, so a
        repeated answer reaches the Runtime under the same ID; else from
        ``callbacks/tree`` for an open question. None for any other callback,
        whose answer goes on as it is.
        """
        adapter = self._adapter
        if session_id != adapter.session_id:
            return None
        state = self._root_state()
        known = state.question_api_id(callback_id) if state is not None else None
        if known is not None or not may_be_question(callback_id):
            return known
        await self.commands.ensure_open()
        tree = await self.commands.transport.request(
            "app_server/session/callbacks/tree",
            CallbacksTreeParams(session_id=session_id),
            CallbacksTreeResponse,
        )
        return next(
            (
                item.callback.id
                for item in tree.callbacks
                if item.session_id == session_id
                and isinstance(item.callback, ClientToolCallback)
                and item.callback.name == USER_QUESTION
                and question_callback_id(
                    item.callback.turn_id, item.callback.tool_call_id
                )
                == callback_id
            ),
            None,
        )

    def answering_question(
        self, session_id: str, api_callback_id: str, output: JsonValue
    ) -> bool:
        """Note the client's answer to the root's question ``api_callback_id``.

        False when the question already took a different answer.
        """
        state = (
            self._root_state()
            if session_id == self._adapter.session_id
            else self._states.get(session_id)
        )
        return state is None or state.answering(api_callback_id, output)

    def answer_refused(
        self, session_id: str, api_callback_id: str, output: JsonValue
    ) -> None:
        """Forget the client's answer ``output`` the runtime did not take."""
        state = (
            self._root_state()
            if session_id == self._adapter.session_id
            else self._states.get(session_id)
        )
        if state is not None:
            state.answer_refused(api_callback_id, output)

    async def _read_state_with(self, item: TreeCallback) -> ApiSessionState:
        """The state of a Session no stream follows here, once it shows ``item``.

        The Runtime lists a callback in ``callbacks/tree`` as soon as it holds
        it, and saves it before its Session's events bring it, so a read in
        between lacks it. The read is taken again, briefly, until it shows the
        callback; past that the last read stands.
        """
        attempts = _CALLBACK_READ_ATTEMPTS
        while True:
            read, extensions = await self._read_page(
                item.session_id, HISTORY_PAGE_WINDOW
            )
            state = ApiSessionState(
                item.session_id,
                self._adapter._session_display_roots(),
                approvals=self._approvals,
                inputs_from_history=self.commands.on_target,
                earlier_inputs=self._earlier_inputs,
                root=item.session_id == self._adapter.session_id,
            )
            await asyncio.to_thread(state.reset, read, extensions)
            attempts -= 1
            if state.holds_callback(item.callback.id) or attempts == 0:
                return state
            await asyncio.sleep(_CALLBACK_READ_WAIT_SECONDS)

    async def flush_events(self) -> None:
        """Wait until the stream published the last event the Session has now.

        API event IDs are opaque, so they can be matched but not ordered.
        """
        if self._closed or self._pump is None or self._pump.done():
            return
        await self._wait_for_latest_root_event()
        await self._flush_subscribers()

    async def _flush_subscribers(self) -> None:
        """Wait until each subscriber sent everything numbered so far."""
        order = (self._adapter._event_id, 2)
        for subscriber in list(self._subscribers):
            await subscriber.flush(order)

    async def read_window(self, window: int) -> ApiHistoryWindow:
        """The root's latest ``window`` history entries, read with ``history/list``.

        ``window`` counts Session API entries, as a tool's call and result are
        two; each window ends where the latest one does, so the adapter cuts
        a client's page from it as on the direct path, whose cursors are
        public entry IDs. While a compact reply is on its way, the window
        ends where the state reads show does, and fills that many public
        entries without replacing the part the client has seen.
        """
        await self.commands.ensure_open()
        visible = await self._visible_progress()
        raw_limit = window
        while visible is None or (
            visible.history_before_cursor is not None
            and len(visible.history or []) < window
        ):
            wide = await self._runtime_history_window(raw_limit)
            visible = await self._visible_progress()
            if visible is None:
                return wide
            visible = _with_older_history(visible, wide)
            if wide.history_before_cursor is None:
                break
            # A tool's call and result share one public entry. A wider raw read
            # may only reach the held suffix, without adding any older entries yet.
            raw_limit *= 2

        history = visible.history or []
        if len(history) > window:
            return ApiHistoryWindow(history[-window:], history[-window].id)
        return ApiHistoryWindow(history, visible.history_before_cursor)

    async def _learn_inputs(
        self, session_id: str, entries: Sequence[HistoryEntry]
    ) -> None:
        """A target Session works its inputs out from the history it reads; a
        local one's entries carry them.
        """
        if self.commands.on_target:
            await self._earlier_inputs.learn(self._pages, session_id, entries)

    async def _runtime_history_window(self, window: int) -> ApiHistoryWindow:
        session_id = self._adapter.session_id
        latest = await self._history_page(
            session_id, ApiPageRequest(limit=window, direction="backward")
        )
        page = await _with_calls_of_results(
            self._history_page, session_id, latest, [], latest.next_cursor
        )
        has_older = page.next_cursor is not None
        await self._learn_inputs(session_id, page.items)
        history = self._public_page(page.items, has_older=has_older)
        return ApiHistoryWindow(
            history=history,
            history_before_cursor=history[0].id if history and has_older else None,
        )

    def _public_page(
        self,
        items: Sequence[HistoryEntry],
        *,
        has_older: bool,
        before_at: int | None = None,
    ) -> list[PublicHistoryEntry]:
        """The public entries of a page of Session API entries, with what the
        app server adds to them.
        """
        adapter = self._adapter
        projection = ApiHistoryProjection(
            adapter.session_id,
            adapter._session_display_roots(),
            inputs_from_history=self.commands.on_target,
            earlier_inputs=self._earlier_inputs,
        )
        return with_app_server_entries(
            projection.reset(items),
            has_older=has_older,
            goal_notices=adapter._goal_notices.notices,
            host_effects=adapter._host_effects.entries,
            mcp_apps=adapter._mcp_apps,
            plugin_owners=adapter._plugin_owners,
            tool_approvals=adapter._tool_approvals,
            before_at=before_at,
        )

    async def list_older(
        self, params: AppHistoryListParams
    ) -> AppHistoryListResponse | None:
        """The page of public history before ``params.cursor``, read from there.

        None for an entry ID, which an earlier build handed out and the caller
        still serves by reading latest windows, unless the window the app server
        holds has that entry and the read goes backwards without a Turn filter:
        then it is read from the entry's position.
        """
        if params.cursor is None:
            return None
        session_id = self._adapter.session_id
        epoch = self._adapter.history_generation
        try:
            cursor = resolve_cursor(params.cursor, session_id=session_id, epoch=epoch)
        except StaleHistoryCursor:
            raise await self._stale_cursor() from None
        reads_backwards_unfiltered = (
            params.turn_id is None and params.sort_direction == "backward"
        )
        if cursor is None and reads_backwards_unfiltered:
            cursor = self._cursor_of_held_entry(params.cursor, epoch)
            if cursor is not None and cursor.epoch != epoch:
                raise await self._stale_cursor()
        if cursor is None:
            return None
        if not reads_backwards_unfiltered:
            raise SessionBackendError(
                ProtocolErrorCode.INVALID_PARAMS,
                "A history cursor reads backwards, without a Turn filter.",
                expected=True,
            )
        await self.commands.ensure_open()
        page = await self._pages.read_page(
            session_id,
            cursor,
            epoch=epoch,
            limit=params.limit,
            byte_cap=WINDOW_MAX_BYTES,
        )
        await self._learn_inputs(session_id, page.entries)
        if self._adapter.history_generation != epoch:
            # A rewind landed while the page was read: it may hold removed history.
            raise await self._stale_cursor()
        return AppHistoryListResponse(
            items=self._public_page(
                page.entries,
                has_older=page.next_cursor is not None,
                before_at=page.newer_at,
            ),
            next_cursor=(
                None if page.next_cursor is None else encode_cursor(page.next_cursor)
            ),
        )

    def _cursor_of_held_entry(self, entry_id: str, epoch: int) -> HistoryCursor | None:
        """The position of an entry ID an earlier build's client sends, when the
        window the app server holds has that entry: no scan of the history is
        needed to read before it.
        """
        state = self._states.get(self._adapter.session_id)
        found = state.history_projection.index_of(entry_id) if state else None
        if state is None or found is None:
            return None
        index, starts_its_entry = found
        return HistoryCursor(
            self._adapter.session_id,
            epoch if state.history_epoch is None else state.history_epoch,
            index,
            include_anchor=not starts_its_entry,
        )

    async def _stale_cursor(self) -> SessionBackendError:
        """The refusal of a cursor that points nowhere now, with a cursor that
        reads the latest history again (None when there is no history).
        """
        session_id = self._adapter.session_id
        epoch = self._adapter.history_generation
        latest = await self._pages.read_page(
            session_id, None, epoch=epoch, limit=1, byte_cap=WINDOW_MAX_BYTES
        )
        anchor = (
            before_cursor(session_id, epoch, latest.entries[0].index + 1)
            if latest.entries
            else None
        )
        return SessionBackendError(
            ProtocolErrorCode.STALE_CURSOR,
            "The history cursor no longer points into this Session's history.",
            data={"reason": "cursor_stale", "anchorCursor": anchor},
            expected=True,
        )

    def older_cursor(
        self, state: ApiSessionState, first_shown: str | None
    ) -> str | None:
        """The cursor that reads before ``first_shown``, the first public entry
        of a window of ``state``; None when it is not an entry of the Runtime.
        An entry that shows as several public entries is read again whole when
        the window starts inside it. When ``first_shown`` is None, reads before
        the oldest API entry in the window.
        """
        if first_shown is not None:
            found = state.history_projection.index_of(first_shown)
            if found is None:
                return None
            index, starts_its_entry = found
            include_anchor = not starts_its_entry
        else:
            index = state.history_projection.oldest_index
            if index is None:
                return None
            include_anchor = False
        return before_cursor(
            self._adapter.session_id,
            (
                self._adapter.history_generation
                if state.history_epoch is None
                else state.history_epoch
            ),
            index,
            include_anchor=include_anchor,
        )

    async def read_turns(self) -> list[PublicTurn]:
        """Every Turn of the root, oldest first, read with ``turns/list``.

        The API's Turns do not name the message that started them: as on the
        direct path, it comes from the entries of the latest history window.
        """
        adapter = self._adapter
        await self.commands.ensure_open()
        session_id = adapter.session_id
        states: list[TurnState] = []
        cursor: str | None = None
        while True:
            listed = await self.commands.transport.request(
                "app_server/session/turns/list",
                ApiTurnsListParams(
                    session_id=session_id,
                    page=ApiPageRequest(
                        limit=HISTORY_PAGE_WINDOW, direction="forward", cursor=cursor
                    ),
                ),
                ApiTurnsListResponse,
            )
            states.extend(listed.page.items)
            cursor = listed.page.next_cursor
            if cursor is None:
                break
        window = await self.read_window(HISTORY_PAGE_WINDOW)
        known = {
            turn.id: turn for turn in turns_from_history(window.history, session_id)
        }
        turns: list[PublicTurn] = []
        session_created_at: int | None = None
        for state in states:
            seen = known.get(state.id)
            started_at = state.started_at
            if started_at is None and seen is not None:
                started_at = seen.started_at
            if started_at is None:
                started_at = state.completed_at
            if started_at is None:
                # As for the latest Turn, the Session's creation stands in.
                if session_created_at is None:
                    session_created_at = await self._session_created_at(session_id)
                started_at = session_created_at
            raw = runtime_turn(state, session_id, {}, fallback_started_at=started_at)
            turn = public_turn(_HARNESS_TURN.validate_python(raw)).model_copy(
                update={"final_answer": final_answer(state)}
            )
            if seen is not None:
                turn = turn.model_copy(update={"input_entry_id": seen.input_entry_id})
            turns.append(turn)
        return turns

    async def read_title(self) -> str | None:
        """The root's title, read with ``session/read``."""
        await self.commands.ensure_open()
        read = await self.commands.transport.request(
            "app_server/session/read",
            ApiSessionReadParams(session_id=self._adapter.session_id),
            ApiSessionReadResponse,
        )
        return read.state.session.title

    async def _session_created_at(self, session_id: str) -> int:
        read = await self.commands.transport.request(
            "app_server/session/read",
            ApiSessionReadParams(session_id=session_id),
            ApiSessionReadResponse,
        )
        return read.state.session.created_at

    async def read_plugin_info(self) -> ApiPluginInfo:
        """What the root Session bound, read with ``plugin/info``.

        A target Session runs no plugins, and asking the runtime would start it.
        """
        if self.commands.on_target:
            return ApiPluginInfo(workdir=self._adapter.cwd)
        await self.commands.ensure_open()
        response = await self.commands.transport.request(
            "app_server/session/plugin/info",
            ApiPluginInfoParams(session_id=self._adapter.session_id),
            ApiPluginInfoResponse,
        )
        return response.info

    async def compact(
        self, params: SessionCompactParams
    ) -> SessionBackendResult[SessionCompactResponse]:
        """Compact through the Session API, replying before the compaction's updates.

        The stream sends the compaction's start, and what the Session committed
        before it, at once. The pump holds every later batch until the reply
        is out: the reply carries the state they lead to, so clients apply
        them after it.
        """
        adapter = self._adapter
        if await self.commands.is_unstarted_on_target():
            raise SessionBackendError(
                ProtocolErrorCode.INTERNAL_ERROR,
                "The compact method is not implemented yet.",
            )
        adapter._hold_events()
        hold: _CompactionHold | None = None
        try:
            async with self._attachment:
                baseline = await self._read(adapter.session_id, HISTORY_PAGE_WINDOW)
                visible = await self._compact_baseline(baseline)
                hold = self._hold = _CompactionHold(baseline, visible)
                self._wake_stream_waiters()
                # A read already waiting when the hold went up now sees this
                # same view. Its own bookmark may be held, or gone for good.
                self._resolve_reads(list(self._pending_reads), visible)
            reply = await harness_call(
                self.commands.compact(params.extra_instructions or None)
            )
            state = await self._settled_compaction(include_state=True)
            assert state is not None
            response = SessionCompactResponse(
                summary=reply.summary or "",
                state=state,
                session_log=await adapter._session_log_summary(),
            )
        except SessionBackendError as exc:
            if exc.code != ProtocolErrorCode.COMPACTION_FAILED:
                adapter._release_event_hold()
                self.release_events()
                adapter._wake_prompt_queue()
                raise
            # Even a fast failure has to deliver its real start first.
            try:
                await self._settled_compaction(include_state=False)
            except BaseException:
                adapter._release_event_hold()
                self.release_events()
                adapter._wake_prompt_queue()
                raise
            exc.after_response, exc.on_response_abandoned = (
                adapter._release_events_after_reply(
                    exc.after_response,
                    exc.on_response_abandoned,
                    on_release=self.release_events,
                )
            )
            raise
        except BaseException:
            adapter._release_event_hold()
            self.release_events()
            adapter._wake_prompt_queue()
            raise
        after_response, on_response_abandoned = adapter._release_events_after_reply(
            None, None, on_release=self.release_events
        )
        return SessionBackendResult(
            response=response,
            after_response=after_response,
            on_response_abandoned=on_response_abandoned,
            # The subscribers have handed out what preceded the prepared updates,
            # which wait for this reply: a normal flush would wait on them.
            events_flushed=hold.prepared is not None,
        )

    async def _compact_baseline(self, baseline: SessionRead) -> PublicSessionState:
        """Extend the published window for reads without replaying old entries as adds."""
        adapter = self._adapter
        live = adapter._translated_state if self._client_translates() else None
        if live is not None and live.history_before_cursor is None:
            return live
        state = await self._state_from_read(baseline)
        wide = self._read_response(state, baseline[0]).state
        # A batch may have arrived during projection. Keep the latest published
        # suffix and metadata, even if the API baseline contains newer entries.
        live = adapter._translated_state if self._client_translates() else None
        return (
            _with_older_history(live, wide)
            if live is not None
            else adapter._state_with_child_summaries(wide)
        )

    async def _settled_compaction(
        self, *, include_state: bool
    ) -> PublicSessionState | None:
        """The compaction's outcome as the reply carries it.

        A read's last event can be a transient delta the target never replays.
        Both runtimes retain the checkpoint's completion: the pump prepares the
        state its update leads to, unless no client translates the stream. A
        preflight failure that never created a checkpoint owes the client no
        start or end.
        """
        adapter = self._adapter
        settled = await self._read(adapter.session_id, HISTORY_PAGE_WINDOW)
        hold = self._hold
        if hold is not None and (
            hold.running is not None
            or hold.seeded is not None
            or hold.checkpoint(settled[0]) is not None
        ):
            async with self._batch_lock:
                # Decided under the pump's lock: it prepares the terminal update
                # only while the reply still waits for it.
                waits = (
                    not hold.settled
                    and self._client_translates()
                    and self._pump is not None
                    and not self._pump.done()
                    and not self._closed
                )
                if not waits:
                    hold.settled = True
            if waits:
                await hold.ready.wait()
                hold.settled = True
            if hold.prepared is not None:
                # The reply covers what the clients were sent before the held
                # updates: it all goes out ahead of it.
                await adapter._flush_queued_host_events()
                await self._flush_subscribers()
                if not include_state:
                    return None
                # The live state holds every entry since the Session opened;
                # the reply carries one window of it, as a read does.
                state = await self._state_from_read(settled)
                window = self._read_response(state, settled[0]).state
                return _from_window_start(hold.prepared, window)
        if not include_state:
            return None
        state = await self._state_from_read(settled)
        return self._read_response(state, settled[0]).state

    def expect_follower_rewind(self) -> None:
        if self._closed:
            return
        task = asyncio.create_task(
            self._run_rewind_reset(),
            name=f"session-api-rewind-{self._adapter.session_id}",
        )
        self._rewind_resets.add(task)
        task.add_done_callback(self._rewind_resets.discard)
        self._rewind_reset_for_adapter = task
        self._rewind_reset_for_follower = task

    def reread_after_failed_rewind(self) -> None:
        """Read the root again after a rewind that failed: it may or may not
        have cut the history, and the state held names the positions of the
        history before it.
        """
        if self._closed:
            return
        task = asyncio.create_task(
            self._run_rewind_reset(),
            name=f"session-api-failed-rewind-{self._adapter.session_id}",
        )
        self._rewind_resets.add(task)
        task.add_done_callback(self._rewind_resets.discard)

    async def _await_rewind_task(self, task: asyncio.Future[bool]) -> bool:
        current = asyncio.current_task()
        cancels_before = current.cancelling() if current is not None else 0
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if current is not None and current.cancelling() > cancels_before:
                raise
            return self._closed

    async def _run_rewind_reset(self) -> bool:
        adapter = self._adapter
        async with self._start_lock:
            if self._closed or adapter.session_id not in self._states:
                return True
            try:
                await self._apply_rewind_locked(update_translated=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "The Session follower could not read the rewound Session; retrying",
                    extra={"session_id": adapter.session_id},
                    exc_info=True,
                )
                return False
            return True

    async def reset_after_rewind(self) -> None:
        """Read the root again: no Session API event removes entries.

        The Session and its latest Turn are taken from the same read as the
        history. The rewind reply carries them, so later updates are patches
        against what the client holds.
        """
        task, self._rewind_reset_for_adapter = self._rewind_reset_for_adapter, None
        if task is not None:
            ok = await self._await_rewind_task(task)
            if ok or self._closed:
                return
        async with self._start_lock:
            if self._closed or self._adapter.session_id not in self._states:
                return
            await self._apply_rewind_locked(update_translated=True)
            if task is not None and self._rewind_reset_for_follower is task:
                satisfied: asyncio.Future[bool] = (
                    asyncio.get_running_loop().create_future()
                )
                satisfied.set_result(True)
                self._rewind_reset_for_follower = satisfied

    async def _reset_root_for_follower_rewind(self) -> bool:
        task, self._rewind_reset_for_follower = self._rewind_reset_for_follower, None
        if task is not None:
            return await self._await_rewind_task(task)
        return await self._run_rewind_reset()

    def _update_translated_from_read_locked(
        self, state: ApiSessionState, read: ApiSessionReadResponse
    ) -> None:
        adapter = self._adapter
        if adapter._translated_state is None:
            return
        reread = self._read_response(state, read).state
        adapter._translated_state = adapter._translated_state.model_copy(
            update={
                "session": reread.session,
                "history": reread.history,
                "turns": reread.turns,
            }
        )

    async def _apply_rewind_locked(self, *, update_translated: bool) -> None:
        adapter = self._adapter
        read_seq = self._next_read_seq()
        read, extensions = await self._read(adapter.session_id, HISTORY_PAGE_WINDOW)
        caught_up = await self._drain_before_reset(read.last_event_id)
        await self._install_root_stream_locked(
            read,
            extensions,
            feed_mode="rewind",
            clear_window=True,
            update_translated=update_translated,
            ensure_pump=True,
            report_unseen=not caught_up,
            read_seq=read_seq,
        )

    def _root_state(self) -> ApiSessionState | None:
        return self._states.get(self._adapter.session_id)

    def _remember_context(self) -> None:
        state = self._root_state()
        if state is not None:
            self._last_context = (
                state.context_usage,
                state.reading_kept,
                state.reading_position,
            )

    def _followed_context_usage(self) -> tuple[JsonObject | None, bool, int | None]:
        """The context reading the followed root state shows, whether a read
        keeps it, and the history position of the newest entry it accounts for.

        The API gives no context size after a rewind or a change of model facts,
        while the Runtime's own state keeps its last reading unless a
        compaction reset it. A new read's state starts from this one to keep it
        too, including when the compaction sits outside the read's page. The
        position lets that read reset the reading for a compaction this state
        has not seen, for example one that ran while no stream followed it.
        """
        state = self._root_state()
        if state is not None:
            return state.context_usage, state.reading_kept, state.reading_position
        if self._last_context is not None:
            return self._last_context
        # A reopened Session: the reading the gauge showed when it was saved.
        metadata = self._adapter._metadata
        if metadata is None or metadata.context_tokens is None:
            return None, True, None
        return (
            context_reading(metadata.context_tokens),
            True,
            metadata.context_tokens_position,
        )

    def shown_context(self) -> tuple[int, int | None] | None:
        """The context size the followed root state shows, if any, and the
        history position of the newest entry it accounts for.
        """
        state = self._root_state()
        if state is not None:
            usage = state.context_usage
            if usage is None:
                return None
            return context_size(usage), state.reading_position
        if self._last_context is not None and self._last_context[0] is not None:
            return context_size(self._last_context[0]), self._last_context[2]
        return None

    def follower_feed(
        self, *, public_turn_fn: Callable[[object], PublicTurn] = public_turn
    ) -> SessionApiFeed:
        """The Session follower's feed, observing this path's session-owned stream."""
        if self._feed is None:
            adapter = self._adapter

            async def start_path_stream(
                on_ready: Callable[[ApiSessionState], None],
            ) -> ApiSessionState | None:
                state = await self.ensure_following(on_ready=on_ready)
                await self._start_gate(initial=True)
                return state

            self._feed = SessionApiFeed(
                adapter.session_id,
                display_roots=adapter._session_display_roots,
                public_turn=public_turn_fn,
                start_path_stream=start_path_stream,
                reset_path_state=self._reset_root_for_follower_rewind,
                rewrite_resolved_callback=adapter._rewrite_timed_out_callback,
            )
        return self._feed

    @property
    def uses_approval_gate(self) -> bool:
        return self._approvals is not None

    def callback_tool_call_id(self, session_id: str, callback_id: str) -> str | None:
        state = self._states.get(session_id)
        return state.callback_tool_call_id(callback_id) if state is not None else None

    def _callback_opened_at(self, session_id: str, callback_id: str) -> int | None:
        state = self._states.get(session_id)
        return state.callback_opened_at(callback_id) if state is not None else None

    def answer_approval(self, callback_id: str, output: ApprovalCallbackOutput) -> bool:
        """Pass the client's answer to the gate; False if it did not ask."""
        return self._approvals is not None and self._approvals.answer(
            callback_id, output
        )

    def check_answered_approval(
        self, callback_id: str, output: JsonValue | None, *, has_error: bool
    ) -> bool:
        """Return True if ``callback_id`` was already answered identically."""
        return self._approvals is not None and self._approvals.check_answered(
            callback_id, output, has_error=has_error
        )

    async def close(self) -> None:
        """Stop the session stream, subscribers, and approval gate."""
        self._closed = True
        try:
            await self._stop()
        finally:
            gate, self._gate = self._gate, None
            if gate is not None:
                gate.detach()

    async def _stop(self) -> None:
        """The close itself; ``close`` stops the gate even when this raises."""
        if self._relist is not None:
            self._relist.cancel()
            self._relist = None
        self._relist_delay = STREAM_RETRY_SECONDS
        self._relist_failures.clear()
        self._remember_context()
        self._end_subscribers()
        self._resolve_reads(list(self._pending_reads))
        self._stream_lost_for_hold()
        self._wake_stream_waiters()
        current = asyncio.current_task()
        self._rewind_reset_for_adapter = None
        self._rewind_reset_for_follower = None
        rewind_resets = list(self._rewind_resets)
        evictions = [
            self._cancel_child_eviction(c) for c in list(self._child_eviction_tasks)
        ]
        self._rewind_resets.clear()
        for task in (*rewind_resets, self._child_recovery, self._pump):
            if task is not None:
                task.cancel()
        child_recovery, self._child_recovery = self._child_recovery, None
        pump, self._pump = self._pump, None
        for task in (*rewind_resets, *evictions, child_recovery, pump):
            if task is None:
                continue
            try:
                await task
            except asyncio.CancelledError:
                if current is not None and current.cancelling():
                    raise
            except Exception:
                pass
        async with self._start_lock:
            if self._relist is not None:
                self._relist.cancel()
                self._relist = None
            streams, self._streams = self._streams, None
            if streams is not None:
                self._closing_streams.add(streams)
            for closing in list(self._closing_streams):
                await self._close_streams_instance(closing)
            self._states.clear()
            self._child_telemetry.clear()
            self._children_without_history.clear()
            self._linked = (None, [])
            self._linked_tool_approvals = 0
            self._client_window_anchor = None
            self._root_observed.clear()
            self._pending_wake_children.clear()
            if self._gate is not None:
                await self._gate.close()
                self._gate = None

    async def _start_gate(self, *, initial: bool = False) -> None:
        """Start the approval gate once, with the approvals still open."""
        transport = self.commands.approvals
        if transport is None or self._approvals is None:
            return
        adapter = self._adapter
        # The rules of every agent type the agents folders of the Session's
        # folder declared when the gate started or at the last subagent call,
        # kept once a rescan drops one: a subagent of a type renamed or deleted
        # while it runs keeps its profile's rules, as a local child keeps its
        # binding until it ends. A move to another folder drops them all: its
        # rules are the new folder's.
        from vibe.app_server._plugins import AgentTypesCache

        held: dict[str, PermissionResolver] = {}
        held_in: list[object] = [adapter._context]
        agent_types = AgentTypesCache()

        def hold() -> None:
            context = adapter._context
            if held_in[0] is not context:
                held.clear()
                held_in[0] = context
            held.update(
                _profile_resolvers(agent_types(context, session_id=adapter.session_id))
            )

        def profile_resolver(name: str) -> PermissionResolver:
            hold()
            # A type the folders never declared here, or dropped before any
            # call could keep its rules, is refused rather than run on the
            # root's: its profile's rules are unknown.
            resolved = held.get(name) or _undeclared_agent_type(name)

            async def _scoped(
                builtin: str, arguments: Mapping[str, Any]
            ) -> PermissionOutcome:
                scoped_session = adapter._context.permissions.with_web_fetch_source(
                    adapter._running.web_fetch_source
                )
                if (
                    denial := scoped_session._builtin_open_url_denial(builtin)
                ) is not None:
                    return denial
                return await resolved(builtin, dict(arguments))

            return _scoped

        async with self._start_lock:
            if self._closed:
                return
            if self._gate is None:
                if adapter._context.config_orchestrator.config.enable_subagents:
                    hold()
                self._gate = ApprovalGate(
                    root_session_id=adapter.session_id,
                    transport=transport,
                    rules=ResolverApprovalRules(
                        # The current context's scoped to this session's own
                        # web_fetch_source so forked / `/clear` sessions sharing
                        # one context never clobber each other.
                        lambda: adapter._context.permissions.with_web_fetch_source(
                            adapter._running.web_fetch_source
                        ).for_session(adapter.session_id),
                        # A declared subagent's calls follow its profile's
                        # rules within the root's, as a local child's do, as
                        # of the last agents rescan. ``"always"`` client tools
                        # are pinned to ``"allow"`` and origin-scoped client
                        # tools to ``"ask"``; tool-scoped ``"ask"`` client tools
                        # are omitted so they take ``provided_default``. Vibe's
                        # own tools are pinned to ``"ask"``, as the local
                        # runtime declares them: the resolver decides each,
                        # then the user, never Smart Approve.
                        profile_resolver=profile_resolver,
                        builtin_modes=lambda: cast(
                            Mapping[str, ToolMode], adapter._adapter_config.tool_modes
                        ),
                        provided_modes=lambda: {
                            **adapter._context.client_tools.pinned_modes(),
                            VIBE_TOOL_GROUP: "ask",
                        },
                        provided_default=lambda: (
                            adapter._adapter_config.provided_tool_mode
                        ),
                        roots=self._approval_roots,
                        remembered_approvals=lambda: adapter._remembered_approvals,
                        workspace=lambda: adapter._session.workspace,
                    ),
                    prompts=self._approvals,
                    mode=SessionMode(
                        bypass=lambda: adapter._adapter_config.bypass_approval,
                        smart_approve=adapter._is_smart_approve_active,
                        can_ask_user=lambda: adapter._scheduled_loops_enabled,
                    ),
                    record=adapter._record_approval_line,
                    facts=self._conversation_facts,
                    policy=smart_approve_policy(
                        routes=adapter._context.classifier_routes,
                        sessions=adapter._context.smart_approve_sessions,
                        telemetry=adapter._emit_classification_telemetry,
                        session_id=lambda: adapter.session_id,
                        fallback_route=_missing_classifier_route,
                        metadata=lambda: (
                            adapter._completion_attribution("classify", 0)
                            if adapter._completion_attribution is not None
                            else {}
                        ),
                        affinity_id=adapter._completion_affinity_id,
                        request_sent=lambda report: (
                            adapter._context.request_sent.record(report)
                        ),
                        budget=lambda: adapter._context.completion_budget.budget,
                        record=lambda call, record: adapter._record_smart_approve(
                            call.session_id, call.tool_call_id, record
                        ),
                    ),
                    timeouts=adapter._approval_timeout_state,
                    on_timeout=adapter._record_gate_approval_timed_out,
                    on_headless_deny=adapter._record_gate_approval_denied_headless,
                    opened_at_lookup=self._callback_opened_at,
                )
            if self._streams is not None and not self._streams.follow_children:
                self._streams.configure_children(
                    follow=True, include_history=self._streams.include_child_history
                )
                self._schedule_child_recovery()
            if initial:
                # A failed startup must reach the Session follower's retry loop:
                # already-open approvals have no later opening event to replay.
                await self._gate.attach()
            else:
                await self._attach_gate()

    def _approval_roots(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        context = self._adapter._context
        writable = tuple(str(root) for root in self._adapter._session.workspace.roots)
        return (
            writable,
            tuple(str(root) for root in context.harness_files.project_roots),
        )

    def _conversation_facts(self, session_id: str) -> ConversationFacts:
        state = self._states.get(session_id)
        is_subagent = session_id != self._adapter.session_id
        starter = self._adapter.starter_session_id
        delegated = is_subagent or (
            starter is not None and self._adapter._session_hosts.of(starter) is None
        )
        if state is None:
            return ConversationFacts(None, (), delegated=delegated)
        last_user_message: str | None = None
        answers: list[str] = []
        for entry in state.history:
            if (
                isinstance(entry, PublicMessageEntry)
                and entry.role == "user"
                and not _is_scheduled_loop_fire(entry)
            ):
                text = entry.text.strip()
                if text:
                    last_user_message = text
                    answers.clear()
            elif (
                isinstance(entry, PublicCallbackEntry)
                and isinstance(entry.detail, UserInputCallbackDetail)
                and isinstance(entry.state, AnsweredCallbackState)
                and isinstance(entry.state.output, UserInputCallbackOutput)
                and not entry.state.output.result.cancelled
            ):
                for item in entry.state.output.result.answers:
                    answer = item.answer.strip()
                    if not answer:
                        continue
                    question = item.question.strip()
                    answers.append(f"{question}: {answer}" if question else answer)
        return ConversationFacts(last_user_message, tuple(answers), delegated=delegated)

    def _gate_open_approvals(
        self, session_id: str, read: ApiSessionReadResponse
    ) -> None:
        """Pass the approvals a subagent's read finds open to the gate: its
        stream, which follows from the read, brings only later ones.
        """
        if self._gate is None:
            return
        for callback in read.state.active_callbacks:
            approval = open_approval(
                session_id,
                callback,
                opened_at_ms=self._callback_opened_at(session_id, callback.id),
            )
            if approval is not None:
                self._gate.opened(approval)

    def _show_approval(self, session_id: str, callback_id: str) -> None:
        """Show a prompt the gate asked about, in stream order."""
        streams = self._streams
        if streams is None:
            return
        streams.add(
            SessionBatch(
                session_id,
                StreamBatch(
                    events=(
                        VibeExtensionEvent(
                            event_id=f"{callback_id}:{APPROVAL_SHOWN}",
                            emitted_at=now_ms(),
                            session_id=session_id,
                            type=APPROVAL_SHOWN,
                            data={"callbackId": callback_id},
                        ),
                    )
                ),
            )
        )

    def _gate_batch(self, session_batch: SessionBatch) -> None:
        """Pass the approvals a batch opened and closed to the gate."""
        gate, approvals = self._gate, self._approvals
        if gate is None or approvals is None:
            return
        for item in session_batch.batch.events:
            match getattr(item, "payload", None):
                case CallbackOpenedEvent(callback=callback):
                    approval = open_approval(
                        session_batch.session_id, callback, opened_at_ms=item.emitted_at
                    )
                    if approval is not None:
                        gate.opened(approval)
                case CallbackResolvedEvent(callback_id=callback_id):
                    gate.resolved(callback_id)
                    approvals.forget(callback_id)
                case _:
                    pass

    async def abandon_compaction_reply(self) -> None:
        """The requesting channel is gone; a new one owes it no reply ordering.

        Serialize with taking the baseline, not with the summarizer. The
        adapter still owns admission until the command ends.
        """
        async with self._attachment:
            self.release_events()

    def release_events(self) -> None:
        """End the compaction hold: its reply is out, abandoned, or never comes."""
        hold, self._hold = self._hold, None
        if hold is None:
            return
        hold.ready.set()
        hold.released.set()
        streams = self._streams
        if hold.prepared is None and streams is not None and not self._closed:
            # Without the terminal update, the pump may keep batches with no
            # later batch to wake it: this one of the app server's own does.
            root_id = self._adapter.session_id
            streams.add(
                SessionBatch(
                    root_id,
                    StreamBatch(
                        events=(
                            VibeExtensionEvent(
                                event_id=f"{uuid4()}:{_COMPACTION_RELEASED}",
                                emitted_at=now_ms(),
                                session_id=root_id,
                                type=_COMPACTION_RELEASED,
                                data={},
                            ),
                        )
                    ),
                )
            )

    def forget_child(self, child_id: str) -> None:
        """Drop a stopped subagent's state: the Harness has unloaded it."""
        self._cancel_child_eviction(child_id)
        self._states.pop(child_id, None)
        self._child_telemetry.pop(child_id, None)
        self._child_metadata.pop(child_id, None)
        self._relist_failures.pop(child_id, None)
        self._children_without_history.discard(child_id)

    def _local_child_execution_metadata(self, child_id: str) -> dict[Any, Any] | None:
        host = self._adapter._host
        child = host.live_child(self._adapter.session_id, child_id) if host else None
        getter = getattr(child, "_runtime_for_host", None)
        meta = getattr(getter(), "_execution_metadata", None) if getter else None
        return meta if isinstance(meta, dict) else None

    def _has_unreported_child_work(self, child_id: str) -> bool:
        if self.commands.on_target:
            self._adapter._drain_target_observations()
            return self._adapter._target_facts.has_unreported_for(child_id)
        return bool(self._local_child_execution_metadata(child_id))

    def _has_pending_child_work(self, child_id: str) -> bool:
        return (
            child_id in self._states
            or child_id in self._adapter._child_states
            or child_id in self._pending_wake_children
            or self._has_unreported_child_work(child_id)
        )

    def _cancel_child_eviction(self, child_id: str) -> asyncio.Task[None] | None:
        task = self._child_eviction_tasks.get(child_id)
        if task is None or task is asyncio.current_task():
            return None
        self._child_eviction_tasks.pop(child_id, None)
        task.cancel()
        return task

    def _resync_child_evictions_locked(self) -> None:
        for child_id in list(self._child_eviction_tasks):
            self._cancel_child_eviction(child_id)
        if self._streams is not None:
            for child_id in self._states:
                self._sync_child_eviction_locked(child_id)

    def _is_child_evictable_locked(
        self, child_id: str, streams: SessionApiStreams
    ) -> bool:
        return (
            not self._closed
            and streams is self._streams
            and child_id != self._adapter.session_id
            and (state := self._states.get(child_id)) is not None
            and state.is_idle()
            and child_id not in self._pending_wake_children
        )

    def _sync_child_eviction_locked(self, child_id: str) -> None:
        self._cancel_child_eviction(child_id)
        streams = self._streams
        if streams is None or not self._is_child_evictable_locked(child_id, streams):
            return
        self._child_eviction_tasks[child_id] = asyncio.create_task(
            self._evict_child_after_grace(child_id, streams),
            name=f"session-api-child-evict-{child_id}",
        )

    async def _evict_child_after_grace(
        self, child_id: str, streams: SessionApiStreams
    ) -> None:
        current = asyncio.current_task()
        retried_unreported = False
        try:
            while True:
                await asyncio.sleep(CHILD_IDLE_EVICTION_GRACE_S)
                async with self._batch_lock:
                    if self._child_eviction_tasks.get(
                        child_id
                    ) is not current or not self._is_child_evictable_locked(
                        child_id, streams
                    ):
                        return
                    if (
                        self._holds_stream()
                        or self._dispatching_batch
                        or bool(self._held_batches and self._held_batches.batches)
                        or streams.has_queued_batches(child_id)
                    ):
                        retried_unreported = False
                        continue
                    stale_unreported = self._has_unreported_child_work(child_id)
                    if stale_unreported and not retried_unreported:
                        retried_unreported = True
                        continue
                    finish = streams.detach_child(child_id)
                    if finish is None:
                        return
                    if stale_unreported:
                        if self.commands.on_target:
                            self._adapter._target_facts.discard_unreported_for(child_id)
                        elif (
                            meta := self._local_child_execution_metadata(child_id)
                        ) is not None:
                            meta.clear()
                    self.forget_child(child_id)
                    self._adapter._demote_child_to_listing(child_id)
                    break
            await finish()
        finally:
            if self._child_eviction_tasks.get(child_id) is current:
                self._child_eviction_tasks.pop(child_id, None)

    async def wake_child(self, child_id: str) -> None:
        """Re-attach an unfollowed subagent after a host-driven wake-up."""
        async with self._start_lock, self._batch_lock:
            if self._closed:
                return
            self._cancel_child_eviction(child_id)
            streams = self._streams
            if streams is None or not streams.follow_children:
                self._pending_wake_children.add(child_id)
            elif child_id in self._states:
                self._pending_wake_children.discard(child_id)
                self._sync_child_eviction_locked(child_id)
            else:
                self._pending_wake_children.add(child_id)
                if events := await self._adopt_registered_subagent(streams, child_id):
                    self._fan_out(events)
        if not self._closed:
            await self._adapter._drain_pending_shell_effects()

    async def catch_up_child(self, child_id: str) -> None:
        """Let the follower publish through the child's current read bookmark.

        Do not install the Runtime snapshot: the child's numbered events must
        continue from the same state the public read returns.
        """
        streams = self._streams
        if (
            streams is None
            or not streams.is_following(child_id)
            or self._holds_stream()
        ):
            return

        async def wait_for_change() -> None:
            if streams is self._streams and not self._holds_stream():
                await self._wait_stream_change()

        try:
            # A replaced or fallen-behind follower may never see this opaque ID.
            # Keep the last coherent projection if catch-up is unavailable.
            async with asyncio.timeout(_DRAIN_TIMEOUT_SECONDS):
                try:
                    _, extensions = await self.commands.transport.read_with_extensions(
                        ApiSessionReadParams(session_id=child_id)
                    )
                except Exception:
                    logger.debug(
                        "Could not read subagent Session %s's bookmark",
                        child_id,
                        exc_info=True,
                    )
                    return
                bookmark = extensions.last_event_id
                while (
                    bookmark
                    and streams is self._streams
                    and streams.is_following(child_id)
                    and not self._holds_stream()
                    and not streams.is_observed(child_id, bookmark)
                ):
                    async with asyncio.TaskGroup() as group:
                        observed = group.create_task(
                            streams.wait_observed(child_id, bookmark)
                        )
                        changed = group.create_task(wait_for_change())
                        _, pending = await asyncio.wait(
                            (observed, changed), return_when=asyncio.FIRST_COMPLETED
                        )
                        for task in pending:
                            task.cancel()
        except TimeoutError:
            return

    async def read_child(self, child_id: str, limit: int) -> SessionReadResponse:
        """Serve an on-demand read for an unfollowed subagent without pinning a stream."""
        await self.commands.ensure_open()
        if limit <= 0:
            params = ApiSessionReadParams(
                session_id=child_id, turns=ApiPageRequest(limit=1, direction="backward")
            )
            read, ext = await self.commands.transport.read_with_extensions(params)
        else:
            read, ext = await self._read(child_id, limit, max_bytes=None)
        state = await self._prepare_child_state(
            child_id, read, ext, cache_metadata=False
        )
        projected = (
            ProjectedHistory(
                entries=state.history[-limit:],
                has_older=bool(read.state.history and read.state.history.next_cursor)
                or len(state.history) > limit,
            )
            if limit > 0
            else None
        )
        snap = HarnessSessionSnapshot(
            state=state.runtime_state(), history_limit=limit, watermark=0
        )
        public = self._adapter._child_read_state(
            child_id, snap, projected_history=projected, metadata=None
        )
        self._adapter._record_loaded_child_listing(child_id, public.session)
        return SessionReadResponse(state=public, last_event_id=public.event_id)

    def _start_index(self, hold: _CompactionHold, batch: SessionBatch) -> int | None:
        """Where ``batch`` adds the root's new between-Turn checkpoint, generating."""
        if (
            batch.session_id != self._adapter.session_id
            or hold.running is not None
            or hold.seeded is not None
        ):
            return None
        for index, item in enumerate(batch.batch.events):
            if (
                isinstance(item, Event)
                and isinstance(item.payload, HistoryEntryAddedEvent)
                and hold.owns(item.payload.entry)
                and item.payload.entry.generation_status == "generating"
            ):
                return index
        return None

    def _compaction_start(
        self, hold: _CompactionHold, batch: SessionBatch
    ) -> SessionBackendEvent | None:
        """Publish only the root's new between-Turn checkpoint, even in a mixed batch.

        The full batch is still translated after the start. Seed just this
        entry in the root's state so replay diffs from what the client has. With
        no client following the stream, a subscriber's snapshot takes it.
        """
        index = self._start_index(hold, batch)
        adapter = self._adapter
        state = self._states.get(adapter.session_id)
        if index is None or state is None:
            return None
        item = batch.batch.events[index]
        assert isinstance(item, Event)
        assert isinstance(item.payload, HistoryEntryAddedEvent)
        assert isinstance(item.payload.entry, CheckpointHistoryEntry)
        (change,) = state.history_projection.apply(item.payload)
        live = adapter._translated_state
        if not self._client_translates() or live is None:
            hold.seeded = item.payload.entry
            return None
        hold.running = item.payload.entry
        adapter._event_id += 1
        live = live.model_copy(
            update={
                "event_id": adapter._event_id,
                "history": [*(live.history or []), change.entry],
            }
        )
        adapter._translated_state = live
        hold.visible = _with_older_history(live, hold.visible)
        return event_envelope(HistoryEntryAdded(change.entry), adapter._event_id)

    def _terminal_batch(self, hold: _CompactionHold, batch: SessionBatch) -> bool:
        return batch.session_id == self._adapter.session_id and any(
            isinstance(item, Event)
            and isinstance(
                item.payload, HistoryEntryAddedEvent | HistoryEntryCompletedEvent
            )
            and hold.owns(item.payload.entry)
            and item.payload.entry.generation_status == "complete"
            for item in batch.batch.events
        )

    async def _raise_event_floor(self) -> None:
        """Keep the client event IDs at or above the adapter's event floor:
        the Runtime's watermark and the IDs earlier app servers streamed.

        A direct Runtime read: the Session API carries no counter that
        survives a reopen.
        """
        adapter = self._adapter
        runtime = await adapter._session.read(
            HarnessSessionReadParams(session_id=adapter.session_id, history_limit=0)
        )
        await adapter._event_id_ceilings.load(adapter.session_id)
        adapter._event_id = max(
            adapter._event_id,
            adapter._event_floor(adapter.session_id, runtime.snapshot.watermark),
        )
        self._event_floor_raised = True

    async def _read(
        self,
        session_id: str,
        history_limit: int,
        max_bytes: int | None = WINDOW_MAX_BYTES,
        drop_lone_results: bool = False,
        on_first_page: Callable[[ApiSessionReadResponse], None] | None = None,
    ) -> tuple[ApiSessionReadResponse, VibeSessionReadResponse]:
        """A read of the latest ``history_limit`` entries, as the direct path counts them.

        The direct path counts a tool's call and result as one entry, the API
        as two (``_filled_page``). Unless ``max_bytes`` is ``None``, the read
        stops early once the entries reach that many bytes of text.
        ``on_first_page`` sees the first page before any older one is read.
        """
        read, extensions = await self._read_page(
            session_id,
            history_limit
            if max_bytes is None
            else min(history_limit, _WINDOW_FIRST_READ),
        )
        if on_first_page is not None:
            on_first_page(read)
        history = read.state.history
        if history is None:
            return read, extensions
        filled = await self._filled_page(
            session_id, history, history_limit, max_bytes, drop_lone_results
        )
        await self._learn_inputs(session_id, filled.items)
        if filled is history:
            return read, extensions
        state = read.state.model_copy(update={"history": filled})
        return read.model_copy(update={"state": state}), extensions

    async def _filled_page(
        self,
        session_id: str,
        history: Page[HistoryEntry],
        limit: int,
        max_bytes: int | None = None,
        drop_lone_results: bool = False,
        keep_lone_results: bool = False,
    ) -> Page[HistoryEntry]:
        """``history``, widened to the latest ``limit`` tools, messages and
        other entries, counting a tool's result with its call.

        A missing entry is at most two API entries, so one older read usually
        fills the page; what it brings past the limit is cut off. A cut page
        keeps the cursor it was read from only to say older entries exist:
        nothing pages from it. Parallel calls come before all their results,
        so a cut can leave a result without its call, which projects to
        nothing: unless ``drop_lone_results``, the page takes the entries the
        reads brought past the limit down to those calls, and reads on for
        them in at most ``_CALL_SEARCH_READS`` more reads
        (``_with_calls_of_results``). The page cursor stays valid while
        entries are appended, so the older reads continue the same page
        however the Session moved on.

        With ``max_bytes``, reading stops once the page holds that many bytes
        of text in whole entries, and the page then keeps only the newest
        entries that reach it (``_within_bytes``). Entry sizes are known only
        once read: each older read asks for the entries the bytes left would
        hold at the last read's average size, and at most ``_WINDOW_GROWTH``
        times as many as that read, so a read passes the budget by at most its
        own entries. Past the budget, it reads on for the calls of the results
        it holds, in at most ``_CALL_SEARCH_READS`` reads. The results still
        without a call are then left out and it reads on for the entries that
        fill the budget in their place, or, with ``keep_lone_results``, stay in
        the page: a page is never short of the results of a group of parallel
        calls, so it can pass ``max_bytes`` by that group.

        With ``drop_lone_results``, a read without ``max_bytes`` leaves out the
        results whose calls it lacks too, as a window cut at the budget does.
        """
        page = history
        size = 0 if max_bytes is None else _text_bytes(page.items)
        last_count, last_size = len(page.items), size
        read_from: str | None = None
        searches = 0
        spill: list[HistoryEntry] = []
        spill_cursor = page.next_cursor
        while True:
            if (
                max_bytes is not None
                and not keep_lone_results
                and size >= max_bytes
                and searches >= _CALL_SEARCH_READS
            ):
                # The results still alone show nothing: the window reads on for entries
                # that fill the budget in their place.
                page = _without_lone_results(page, page.next_cursor)
                size = _text_bytes(page.items)
                last_count, last_size = len(page.items), size
            if not (
                page.next_cursor is not None
                and (missing := limit - _counted_entries(page.items)) > 0
                and (
                    max_bytes is None
                    or size < max_bytes
                    or (searches < _CALL_SEARCH_READS and _lone_results(page.items))
                )
            ):
                break
            wanted = 2 * missing
            if max_bytes is not None:
                growth = _WINDOW_GROWTH * max(last_count, 1)
                if size < max_bytes:
                    average = max(last_size // max(last_count, 1), 1)
                    wanted = min(wanted, growth, max(1, (max_bytes - size) // average))
                else:
                    searches += 1
                    wanted = min(
                        wanted, max(growth, 2 * len(_lone_results(page.items)))
                    )
            read_from = page.next_cursor
            older = await self._history_page(
                session_id,
                ApiPageRequest(limit=wanted, direction="backward", cursor=read_from),
            )
            if max_bytes is not None:
                last_count, last_size = len(older.items), _text_bytes(older.items)
                size += last_size
            items, spill = _split_at_limit([*page.items, *older.items], limit)
            spill_cursor = older.next_cursor
            cut = bool(spill)
            page = page.model_copy(
                update={
                    "items": items,
                    "next_cursor": page.next_cursor if cut else older.next_cursor,
                }
            )
        if not drop_lone_results:
            page = await _with_calls_of_results(
                self._history_page, session_id, page, spill, spill_cursor
            )
        if max_bytes is None:
            if drop_lone_results:
                return _without_lone_results(page, page.next_cursor or read_from)
            return page
        return _within_bytes(
            page, max_bytes, page.next_cursor or read_from, keep_lone_results
        )

    async def has_steer_entry(self, *, turn_id: str, message_entry_id: str) -> bool:
        """Walk history pages backward to confirm a steered user message landed."""
        await self.commands.ensure_open()
        cursor: str | None = None
        seen_cursors: set[str] = set()
        found_index: int | None = None
        min_other_index: int | None = None
        while True:
            page = await self._history_page(
                self._adapter.session_id,
                ApiPageRequest(limit=200, direction="backward", cursor=cursor),
            )
            for entry in page.items:
                if entry.turn_id != turn_id:
                    continue
                if entry.id == message_entry_id:
                    if not (
                        isinstance(entry, MessageHistoryEntry) and entry.role == "user"
                    ):
                        return False
                    found_index = entry.index
                elif min_other_index is None or entry.index < min_other_index:
                    min_other_index = entry.index
            if (
                found_index is not None
                and min_other_index is not None
                and min_other_index < found_index
            ):
                return True
            if page.next_cursor is None or page.next_cursor in seen_cursors:
                return False
            seen_cursors.add(page.next_cursor)
            cursor = page.next_cursor

    async def _history_page(
        self, session_id: str, page: ApiPageRequest
    ) -> Page[HistoryEntry]:
        listed = await self.commands.transport.request(
            "app_server/session/history/list",
            SessionHistoryListParams(session_id=session_id, page=page),
            SessionHistoryListResponse,
        )
        return listed.page

    async def _read_page(
        self, session_id: str, history_limit: int
    ) -> tuple[ApiSessionReadResponse, VibeSessionReadResponse]:
        epoch = self._adapter.history_generation
        read, extensions = await self.commands.transport.read_with_extensions(
            ApiSessionReadParams(
                session_id=session_id,
                history=ApiPageRequest(limit=history_limit, direction="backward"),
                turns=ApiPageRequest(limit=1, direction="backward"),
            )
        )
        return _stamped(read, epoch), extensions

    def _runtime_state(self, state: ApiSessionState) -> HarnessPublicSessionState:
        """The Runtime-format state of the page, for the telemetry helpers."""
        runtime = state.runtime_state()
        return runtime.model_copy(
            update={
                "history": runtime.history.model_copy(
                    update={"entries": state.history_projection.raw_entries}
                )
            }
        )

    def _read_response(
        self,
        state: ApiSessionState,
        read: ApiSessionReadResponse | None = None,
        *,
        event_id: int | None = None,
        has_older: bool = False,
        live_from: PublicSessionState | None = None,
        history_limit: int | None = None,
    ) -> SessionReadResponse:
        """Vibe's read response for one Session API state.

        A read carries open callbacks as history entries, as a resync must.
        A live update from the state the client holds (``live_from``) leaves
        them out: the callback's own events add it. It also links MCP app
        routes only to the entries that changed (see ``_linked_history``).
        """
        has_older = has_older or (
            read is not None
            and read.state.history is not None
            and read.state.history.next_cursor is not None
        )
        if live_from is not None:
            projected = ProjectedHistory(
                entries=self._linked_history(state, live_from),
                has_older=has_older,
                apps_linked=True,
            )
        else:
            entries = state.history
            if history_limit is not None and len(entries) > history_limit:
                entries = entries[-history_limit:] if history_limit > 0 else []
                has_older = True
            projected = ProjectedHistory(
                entries=entries,
                has_older=has_older,
                older_cursor=(
                    self.older_cursor(state, entries[0].id if entries else None)
                    if has_older and (entries or history_limit != 0)
                    else None
                ),
            )
        response = self._adapter._root_read_response(
            HarnessSessionSnapshot(
                state=state.runtime_state(), history_limit=0, watermark=0
            ),
            event_id=event_id,
            projected_history=projected,
        )
        current = _with_final_answers(response.state, state)
        if live_from is None:
            current = with_callbacks_in_history(current)
        return response.model_copy(update={"state": current})

    def _linked_history(
        self, state: ApiSessionState, client_state: PublicSessionState
    ) -> list[PublicHistoryEntry]:
        """The root's history with its MCP app routes and plugin owners linked.

        An entry links the same route each time (``SessionMcpApps`` keeps the
        first lookup) and the same plugin once named (``SessionPluginOwners``),
        so the entries no event replaced since the last update
        keep their linked copies. An entry the client holds as a settled
        callback takes the client's copy here too, as
        ``_with_settled_callbacks_kept`` does afterwards, so that later updates
        still share it with the client: a changed entry, or any entry once a
        callback was resolved since the last update.
        """
        projection = state.history_projection
        history, unchanged = projection.take_history()
        source, linked = self._linked
        adapter = self._adapter
        start = unchanged if source is projection else 0
        approvals = getattr(adapter, "_tool_approvals", None)
        changed = adapter._plugin_owners.apply(adapter._mcp_apps.apply(history[start:]))
        linked = [*linked[:start], *changed]
        if approvals:
            approval_count = len(approvals)
            if approval_count != self._linked_tool_approvals:
                linked = apply_tool_approvals(linked, approvals)
                self._linked_tool_approvals = approval_count
            elif changed:
                linked[start:] = apply_tool_approvals(changed, approvals)
        # A resolution sent since the last update can name any entry; otherwise
        # only the changed entries can need the client's copy.
        if self._question_resolved:
            start = 0
            self._question_resolved = False
        if any(_is_settled_callback(entry) for entry in linked[start:]):
            settled = {
                entry.id: entry
                for entry in client_state.history or []
                if _is_settled_callback(entry)
            }
            linked[start:] = [settled.get(entry.id, entry) for entry in linked[start:]]
        self._linked = (projection, linked)
        anchor = self._client_window_anchor
        if anchor is None:
            return list(linked)
        anchor_id, inclusive = anchor
        for index, entry in enumerate(linked):
            if entry.id == anchor_id:
                return list(linked[index:] if inclusive else linked[index + 1 :])
        self._client_window_anchor = None
        return list(linked)

    async def _prepare_child_state(
        self,
        child_id: str,
        read: ApiSessionReadResponse,
        extensions: VibeSessionReadResponse,
        *,
        cache_metadata: bool = True,
    ) -> ApiSessionState:
        state = ApiSessionState(
            child_id,
            self._adapter._session_display_roots(),
            approvals=self._approvals,
            inputs_from_history=self.commands.on_target,
            earlier_inputs=self._earlier_inputs,
            root=False,
        )
        await asyncio.to_thread(state.reset, read, extensions)
        if cache_metadata:
            await self._read_child_metadata([child_id])
        return state

    async def _read_child_metadata(self, child_ids: Sequence[str]) -> None:
        """Read the subagents' ``meta.json`` off the event loop, for the public
        state ``_child_public_state`` builds next.
        """
        if not child_ids:
            return
        storage_root = self._adapter._storage_root
        read = await asyncio.to_thread(
            lambda: {
                child_id: read_session_metadata(
                    unified_session_dir(storage_root, child_id)
                )
                for child_id in child_ids
            }
        )
        self._child_metadata.update(read)

    def _commit_child_state_locked(
        self, child_id: str, state: ApiSessionState, *, has_history: bool
    ) -> PublicSession | None:
        adapter = self._adapter
        previous_listing = adapter._child_listings.pop(child_id, None)
        self._pending_wake_children.discard(child_id)
        self._states[child_id] = state
        adapter._child_states[child_id] = self._child_public_state(state)
        from vibe.app_server._unified_harness_backend_adapter import (
            _entry_effect_id,
            _ShellTelemetry,
            _terminal_compaction_effect,
            _terminal_effect_call_id,
            _terminal_tool_effect,
        )

        telemetry = self._child_telemetry.setdefault(
            child_id, _ChildTelemetry(_ShellTelemetry())
        )
        adapter._read_child_process_effects(
            child_id,
            state.background_processes(),
            created_at=adapter._child_states[child_id].session.created_at,
        )
        # A read without history says nothing about the child's past effects:
        # the first read that carries it seeds them.
        if has_history:
            adapter._read_child_shell_effects(
                child_id,
                state.history_projection.raw_entries,
                created_at=adapter._child_states[child_id].session.created_at,
            )
        on_target = self.commands.on_target
        if on_target:
            adapter._drain_target_observations()
        for entry in state.history_projection.raw_entries:
            telemetry.observe_message(entry)
            if (
                _terminal_tool_effect(entry) is not None
                or _terminal_compaction_effect(entry) is not None
            ):
                effect_id = _entry_effect_id(entry) or entry.get("id")
                if isinstance(effect_id, str):
                    try:
                        metadata = self.commands.transport._take_execution_metadata(
                            child_id, effect_id
                        )
                    except Exception:
                        logger.debug(
                            "Child execution metadata lookup failed", exc_info=True
                        )
                        metadata = None
                    if metadata is not None:
                        self._record_child_telemetry(
                            state, [entry], {effect_id: metadata}
                        )
                        continue
                    # A target Session has no such metadata: its observations
                    # tell which entries this process ran and did not report.
                    call_id = entry.get("toolCallId")
                    if on_target and adapter._target_facts.unreported(
                        child_id, call_id if isinstance(call_id, str) else effect_id
                    ):
                        self._record_child_telemetry(state, [entry])
                        continue
                    telemetry.recorded.add(effect_id)
                    telemetry.shell.quality(
                        entry, adapter._context.permissions.command_environment
                    )
            elif on_target and (call_id := _terminal_effect_call_id(entry)) is not None:
                adapter._target_facts.take_approval(child_id, call_id)
        return previous_listing

    async def _adopt_child(
        self,
        child_id: str,
        read: ApiSessionReadResponse,
        extensions: VibeSessionReadResponse,
    ) -> None:
        state = await self._prepare_child_state(child_id, read, extensions)
        self._commit_child_state_locked(
            child_id, state, has_history=read.state.history is not None
        )

    def _child_public_state(self, state: ApiSessionState) -> PublicSessionState:
        return self._adapter._child_read_state(
            state.session_id,
            HarnessSessionSnapshot(
                state=state.runtime_state(), history_limit=0, watermark=0
            ),
            projected_history=ProjectedHistory(entries=state.history, has_older=False),
            metadata=self._child_metadata.get(state.session_id),
        )

    def _has_client_consumers(self) -> bool:
        return bool(self._subscribers) or self._pending_subscriber is not None

    def _client_translates(self) -> bool:
        """Whether the pump numbers the stream's updates for a client now."""
        return (
            self._has_client_consumers() and self._adapter._translated_state is not None
        )

    def _publish_announced(self, event: SessionBackendEvent) -> None:
        """Put a session event the Host announced, already numbered, behind
        the events each client has queued (``announce``).
        """
        self._fan_out([event])

    def _fan_out_held_announcements(self) -> None:
        """Number and fan out what was announced while a batch was held,
        behind that batch's events.
        """
        adapter = self._adapter
        state = adapter._translated_state
        if (
            state is None
            or adapter._holding_announcements
            or not adapter._held_announcements
            or not adapter._events_subscribed
            or not self._takes_announcements()
        ):
            return
        events, adapter._translated_state = adapter._number_held_announcements(state)
        if events:
            self._fan_out(events)
        adapter._announcements_delivered()

    def _takes_announcements(self) -> bool:
        """Whether a client queue is still open to take an announcement.

        Once a failed batch has failed every queue, one numbered and fanned
        out would be dropped, its ID covered by the next read, which carries no
        artifacts: it stays held, and the stream's end sends it off the stream
        (`_finish_event_stream`).
        """
        pending = self._pending_subscriber
        return any(not subscriber.closed for subscriber in self._subscribers) or (
            pending is not None and not pending.closed
        )

    def _fan_out(self, events: Sequence[SessionBackendEvent]) -> None:
        if self._unsent is not None:
            # Behind a prepared compact reply's updates, which wait for it.
            self._unsent_events.extend(events)
            return
        if not self._has_client_consumers():
            return
        # Each event keeps its place among the Host's own (``_HostShell.put``):
        # the root's event ID, or the last one numbered before it.
        host = self._adapter._host_shell
        last = host.fence if host.fence is not None else self._adapter._event_id
        ordered: list[tuple[_Order, SessionBackendEvent]] = []
        for event in events:
            if event.event_id is not None and not event.child_session:
                last = event.event_id
                ordered.append(((last, 0), event))
            else:
                ordered.append(((last, 1), event))
        first = self._fanned_out
        self._fanned_out += len(ordered)
        for subscriber in self._subscribers:
            for number, (order, event) in enumerate(ordered, first):
                subscriber.put(event, number, order)
        pending = self._pending_subscriber
        if pending is not None:
            for number, (order, event) in enumerate(ordered, first):
                if not pending.put(event, number, order):
                    if self._pending_subscriber is pending:
                        self._pending_subscriber = None
                    break

    def _end_subscribers(self) -> None:
        pending, self._pending_subscriber = self._pending_subscriber, None
        if pending is not None:
            pending.close()
        for subscriber in list(self._subscribers):
            subscriber.close()

    def _fail_subscribers(self, error: BaseException) -> None:
        pending, self._pending_subscriber = self._pending_subscriber, None
        if pending is not None:
            pending.fail(error)
        for subscriber in list(self._subscribers):
            subscriber.fail(error)

    async def _close_streams_instance(self, streams: SessionApiStreams) -> None:
        self._closing_streams.add(streams)
        await streams.close()
        self._closing_streams.discard(streams)

    async def _close_stream(self, streams: SessionApiStreams) -> None:
        async with self._batch_lock:
            if self._streams is streams:
                self._streams = None
                self._resync_child_evictions_locked()
                self._resolve_reads(list(self._pending_reads))
                self._stream_lost_for_hold()
                self._wake_stream_waiters()
            self._closing_streams.add(streams)
        await self._close_streams_instance(streams)

    def _schedule_child_recovery(self) -> None:
        if self._closed:
            return
        self._child_recovery_needed = True
        if self._streams is None:
            return
        task = self._child_recovery
        if task is not None and not task.done():
            return
        self._child_recovery = asyncio.create_task(
            self._recover_children(),
            name=f"session-api-children-{self._adapter.session_id}",
        )

    async def _recover_children(self) -> None:
        delay = _RETRY_SECONDS
        while not self._closed:
            self._child_recovery_needed = False
            streams = self._streams
            if streams is None or not streams.follow_children:
                return
            outcome = await self._recover_children_once(streams)
            if self._closed:
                return
            if outcome == "replaced":
                if self._child_recovery_needed and self._streams is not None:
                    delay = _RETRY_SECONDS
                    continue
                return
            if outcome == "ok":
                if self._child_recovery_needed:
                    delay = _RETRY_SECONDS
                    continue
                return
            await asyncio.sleep(delay)
            delay = min(delay * 2, _RETRY_MAX_SECONDS)

    async def _prepare_adopted_child(
        self, streams: SessionApiStreams, child_id: str
    ) -> tuple[ApiSessionReadResponse, ApiSessionState] | None:
        child_read = await streams.add_child(child_id, follow=False)
        if child_read is None:
            return None
        try:
            await self._adapter._event_id_ceilings.load(child_id)
            child_state = await self._prepare_child_state(child_id, *child_read)
        except BaseException:
            streams.release_child(child_id)
            raise
        return child_read[0], child_state

    def _rollback_child_state_locked(
        self,
        child_id: str,
        previous_child_state: PublicSessionState | None,
        previous_listing: PublicSession | None = None,
    ) -> None:
        self.forget_child(child_id)
        if previous_child_state is None:
            self._adapter._child_states.pop(child_id, None)
        else:
            self._adapter._child_states[child_id] = previous_child_state
        if previous_listing is not None and child_id not in self._adapter._child_states:
            self._adapter._child_listings[child_id] = previous_listing

    def _commit_adopted_child_locked(
        self,
        streams: SessionApiStreams,
        child_id: str,
        child_read: ApiSessionReadResponse,
        child_state: ApiSessionState,
    ) -> list[SessionBackendEvent]:
        previous_child_state = self._adapter._child_states.get(child_id)
        previous_listing = self._adapter._child_listings.get(child_id)
        try:
            self._commit_child_state_locked(
                child_id, child_state, has_history=child_read.state.history is not None
            )
            if child_read.state.history is not None:
                self._children_without_history.discard(child_id)
            else:
                self._children_without_history.add(child_id)
            streams.mark_baseline(child_id, child_read.last_event_id)
            events = self._emit_adopted_child_events_locked(
                child_id,
                child_read,
                child_state,
                reattached=previous_listing is not None,
            )
            streams.start_child(child_id, child_read.last_event_id)
        except BaseException as exc:
            self._rollback_child_state_locked(
                child_id, previous_child_state, previous_listing
            )
            released = streams.release_child(child_id)
            if (
                released
                and isinstance(exc, Exception)
                and not self._closed
                and streams is self._streams
            ):
                self._schedule_child_recovery()
            raise
        self._adapter._absorb_unloaded_child_usage(child_id, previous_listing)
        self._gate_open_approvals(child_id, child_read)
        self._sync_child_eviction_locked(child_id)
        return events

    async def _recover_children_once(
        self, streams: SessionApiStreams
    ) -> Literal["ok", "retry", "replaced"]:
        try:
            child_ids = await streams.active_subagents(include_new=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            if self._closed or self._streams is not streams:
                return "replaced"
            logger.warning(
                "Could not re-list subagents for Session %s; retrying",
                self._adapter.session_id,
                exc_info=True,
            )
            return "retry"
        async with self._batch_lock:
            self._fan_out_child_summaries_locked(streams=streams)
        had_failure = False
        adopted_any = False
        for child_id in child_ids:
            if self._closed or self._streams is not streams:
                return "replaced"
            try:
                prepared = await self._prepare_adopted_child(streams, child_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                had_failure = True
                logger.warning(
                    "Could not recover subagent Session %s; retrying",
                    child_id,
                    exc_info=True,
                )
                continue
            if prepared is None:
                continue
            child_read, child_state = prepared
            try:
                async with self._batch_lock:
                    if self._closed or self._streams is not streams:
                        return "replaced"
                    events = self._commit_adopted_child_locked(
                        streams, child_id, child_read, child_state
                    )
                    if events:
                        self._fan_out(events)
                await self._adapter._drain_pending_shell_effects()
                adopted_any = True
            except asyncio.CancelledError:
                raise
            except Exception:
                had_failure = True
                logger.warning(
                    "Could not commit recovered subagent Session %s; retrying",
                    child_id,
                    exc_info=True,
                )
            finally:
                streams.release_child(child_id)
        if self._closed or self._streams is not streams:
            return "replaced"
        if adopted_any and self._gate is not None:
            await self._attach_gate()
        return "retry" if had_failure else "ok"

    def _feed_tool_bridge_batch(self, session_batch: SessionBatch) -> None:
        bridge = self._adapter._tool_bridge
        if bridge is None:
            return
        root_id = self._adapter.session_id
        for item in session_batch.batch.events:
            if isinstance(item, VibeExtensionEvent):
                if (
                    item.type == SUBAGENT_REGISTERED
                    and session_batch.session_id == root_id
                ):
                    child_id = item.data.get("sessionId")
                    if isinstance(child_id, str):
                        bridge.registered(child_id)
                continue
            if isinstance(item, Event):
                payload = item.payload
                if isinstance(payload, CallbackOpenedEvent):
                    bridge.opened(session_batch.session_id, payload.callback)
                elif isinstance(payload, CallbackResolvedEvent):
                    bridge.resolved(payload.callback_id)

    async def _recover_after_backoff(self, delay: float, *, immediate: bool) -> float:
        if not immediate:
            await asyncio.sleep(delay)
            delay = min(delay * 2, _RETRY_MAX_SECONDS)
        if not self._closed and self._streams is None:
            await self._recover_stream(reset_history=self._pending_reset)
        return delay

    async def _pump_stream(self) -> None:
        delay = _RETRY_SECONDS
        logged = False
        first_install = self._streams is None
        try:
            while not self._closed:
                streams = self._streams
                if streams is None:
                    delay = await self._recover_after_backoff(
                        delay, immediate=first_install
                    )
                    first_install = False
                    continue
                outcome, progressed = await self._pump_one_stream(
                    streams, logged=logged
                )
                if progressed:
                    delay = _RETRY_SECONDS
                    logged = False
                if outcome == "ended":
                    await self._close_stream(streams)
                    async with self._batch_lock:
                        if not self._closed and self._streams is not None:
                            delay = _RETRY_SECONDS
                            logged = False
                            continue
                        if self._pump is asyncio.current_task():
                            self._pump = None
                    self._end_subscribers()
                    return
                if outcome == "replaced":
                    delay = _RETRY_SECONDS
                    logged = False
                    continue
                if outcome == "gap":
                    self._pending_reset = True
                    await self._recover_stream(reset_history=True)
                    delay = _RETRY_SECONDS
                    logged = False
                    continue
                logged = True
                delay = await self._recover_after_backoff(delay, immediate=False)
        finally:
            self._held_batches = None
            if self._pump is asyncio.current_task():
                self._pump = None
            self._resolve_reads(list(self._pending_reads))
            self._stream_lost_for_hold()
            self._wake_stream_waiters()

    async def _pump_one_stream(
        self, streams: SessionApiStreams, *, logged: bool
    ) -> tuple[Literal["ended", "replaced", "gap", "lost"], bool]:
        iterator = aiter(streams)
        progressed = False
        outcome: Literal["ended", "replaced", "gap", "lost"] = "replaced"
        # The batches a compaction hold kept from this stream, in order.
        held = self._held_batches = _HeldBatches()
        while not self._closed and self._streams is streams:
            try:
                async with self.commands.translate_stream_gaps():
                    session_batch = await anext(iterator)
            except StopAsyncIteration:
                outcome = "replaced" if self._streams is not streams else "ended"
                break
            except asyncio.CancelledError:
                raise
            except SessionEventGapError as exc:
                if self._streams is not streams:
                    break
                logger.warning(
                    "The Session API stream fell behind for Session %s; reading again",
                    self._adapter.session_id,
                    exc_info=True,
                )
                self._fail_subscribers(exc)
                await self._close_stream(streams)
                outcome = "gap"
                break
            except Exception as exc:
                if self._streams is not streams:
                    break
                if not logged:
                    logger.warning(
                        "Lost the Session API stream for Session %s; resuming",
                        self._adapter.session_id,
                        exc_info=True,
                    )
                self._fail_subscribers(exc)
                await self._close_stream(streams)
                outcome = "lost"
                break
            if self._streams is not streams:
                break
            self._dispatching_batch = True
            try:
                self._feed_tool_bridge_batch(session_batch)
                await self._dispatch_batch(streams, session_batch, held)
            finally:
                self._dispatching_batch = False
            if self._closed:
                outcome = "ended"
                break
            if self._streams is not streams:
                break
            progressed = True
            logged = False
        if self._held_batches is held:
            self._held_batches = None
        return outcome, progressed

    async def _prefetch_registered_subagents(
        self, streams: SessionApiStreams, session_batch: SessionBatch
    ) -> dict[str, tuple[ApiSessionReadResponse, ApiSessionState] | None]:
        adapter = self._adapter
        if session_batch.session_id != adapter.session_id or not getattr(
            streams, "follow_children", True
        ):
            return {}
        prefetched: dict[
            str, tuple[ApiSessionReadResponse, ApiSessionState] | None
        ] = {}
        try:
            for item in session_batch.batch.events:
                if not (
                    isinstance(item, VibeExtensionEvent)
                    and item.type == SUBAGENT_REGISTERED
                ):
                    continue
                child_id = item.data.get("sessionId")
                if not isinstance(child_id, str) or child_id in prefetched:
                    continue
                try:
                    prefetched[child_id] = await self._prepare_adopted_child(
                        streams, child_id
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.warning(
                        "Could not open registered subagent Session %s; retrying",
                        child_id,
                        exc_info=True,
                    )
                    if self._streams is streams:
                        self._schedule_child_recovery()
                    prefetched[child_id] = None
        except BaseException:
            for child_id, prepared in prefetched.items():
                if prepared is not None:
                    streams.release_child(child_id)
            raise
        return prefetched

    def _release_prefetched_children(
        self,
        streams: SessionApiStreams,
        prefetched: dict[str, tuple[ApiSessionReadResponse, ApiSessionState] | None],
    ) -> None:
        released_any = False
        for child_id, prepared in prefetched.items():
            if prepared is not None and streams.release_child(child_id):
                released_any = True
        if released_any and not self._closed and streams is self._streams:
            self._schedule_child_recovery()

    async def _dispatch_batch(
        self,
        streams: SessionApiStreams,
        session_batch: SessionBatch,
        held: _HeldBatches,
    ) -> None:
        """Process ``session_batch``, or hold it while a compact reply is on its way.

        A hold sends the compaction's start, and what the Session committed
        before it, at once; it keeps the rest until the reply is out.
        """
        hold = self._hold
        if held.batches and held.owner is not hold:
            # The hold ended without its terminal update, as a refused or an
            # abandoned compaction does: what it kept goes out first.
            batches, held.batches = held.batches, []
            if not await self._process_batches(streams, batches):
                return
        if any(
            isinstance(item, VibeExtensionEvent) and item.type == _COMPACTION_RELEASED
            for item in session_batch.batch.events
        ):
            return
        if hold is None:
            await self._process_batch(streams, session_batch)
            return
        held.owner = hold
        if (index := self._start_index(hold, session_batch)) is not None:
            # What the Runtime committed before the start is not this
            # compaction's update. It goes out first, so the client adds
            # entries in the Session's order whatever the outcome.
            earlier, session_batch = _split_before(session_batch, index)
            batches, held.batches = [*held.batches, *earlier], []
            if not await self._process_batches(streams, batches):
                return
        held.batches.append(session_batch)
        async with self._batch_lock:
            if self._closed or streams is not self._streams:
                return
            if (start := self._compaction_start(hold, session_batch)) is not None:
                self._fan_out([start])
        if self._terminal_batch(hold, session_batch):
            batches, held.batches = held.batches, []
            await self._deliver_compaction(streams, hold, batches)

    async def _process_batches(
        self, streams: SessionApiStreams, batches: Sequence[SessionBatch]
    ) -> bool:
        """Process ``batches`` in order; False once the stream is closed or replaced."""
        for batch in batches:
            if self._closed or streams is not self._streams:
                return False
            await self._process_batch(streams, batch)
        return not self._closed and streams is self._streams

    async def _deliver_compaction(
        self,
        streams: SessionApiStreams,
        hold: _CompactionHold,
        batches: list[SessionBatch],
    ) -> None:
        """Number the held batches for the compact reply, then send them after it.

        The reply carries the state they lead to, so a client applies them
        after it. When the reply no longer waits for them, or no client
        follows the stream, they go out after it as any batch does.
        """
        host = self._adapter._host_shell
        try:
            notifications = await self._prepare_compaction(streams, hold, batches)
            if notifications is None:
                hold.ready.set()
                await hold.released.wait()
                await self._process_batches(streams, batches)
                return
            await hold.released.wait()
            async with self._batch_lock:
                if self._closed:
                    return
                unsent, self._unsent_events = self._unsent_events, []
                self._unsent = None
                self._fan_out([*notifications, *unsent])
                # The Host's writes held behind the reply take their IDs after
                # it all, its announcements with them in the order made; then
                # what was held before (`_number_held_announcements`).
                host.close_compact_prefix()
                self._fan_out_held_announcements()
                if streams is self._streams:
                    for batch in batches:
                        self._acknowledge_dropped(streams, batch)
                        self._mark_processed_locked(streams, batch)
        finally:
            if self._unsent is hold:
                # Nothing sends the prepared updates now: keep neither the
                # Host's writes nor a subscriber waiting for them.
                self._unsent = None
                self._unsent_events.clear()
                host.close_compact_prefix()
            hold.ready.set()
            hold.delivered.set()

    async def _prepare_compaction(
        self,
        streams: SessionApiStreams,
        hold: _CompactionHold,
        batches: list[SessionBatch],
    ) -> list[SessionBackendEvent] | None:
        """The held batches' client events, numbered for the reply; None when the
        reply does not wait for them.

        Until they go out, a read shows the state before them, a subscriber
        waits, and what else is fanned out waits behind them.
        """
        adapter = self._adapter
        host = adapter._host_shell
        if hold.ready.is_set() or hold.settled:
            return None
        prefetched = [
            await self._prefetch_registered_subagents(streams, batch)
            for batch in batches
        ]
        try:
            async with self._batch_lock:
                if (
                    self._closed
                    or streams is not self._streams
                    or hold.ready.is_set()
                    or hold.settled
                    or not self._client_translates()
                ):
                    return None
                # Host writes from now on wait behind these updates, in an
                # earlier compaction's prefix if one is still open.
                host.hold_compact_prefix(adapter._metadata)
                hold.freeze_reads(adapter._translated_state)
                self._unsent = hold
                notifications: list[SessionBackendEvent] = []
                with self._fencing_host_events():
                    for batch, children in zip(batches, prefetched, strict=True):
                        self._begin_root_batch(batch)
                        notifications.extend(
                            await self._translated_batch_locked(
                                streams, batch, children
                            )
                        )
                live = adapter._translated_state
                hold.prepared = (
                    hold.visible
                    if live is None
                    else _with_older_history(live, hold.visible)
                )
                hold.ready.set()
                return notifications
        finally:
            for children in prefetched:
                self._release_prefetched_children(streams, children)

    async def _process_batch(
        self, streams: SessionApiStreams, session_batch: SessionBatch
    ) -> None:
        prefetched = await self._prefetch_registered_subagents(streams, session_batch)
        try:
            async with self._batch_lock:
                if self._closed or streams is not self._streams:
                    return
                self._acknowledge_dropped(streams, session_batch)
                self._begin_root_batch(session_batch)
                adapter = self._adapter
                # The batch's events are numbered before they are fanned out:
                # one announced in between follows them, not ahead of them.
                with adapter._holding_announcements_for_update():
                    with self._fencing_host_events():
                        events = await self._translated_batch_locked(
                            streams, session_batch, prefetched
                        )
                        if events:
                            self._fan_out(events)
                    adapter._announcements_delivered()
                self._fan_out_held_announcements()
                self._mark_processed_locked(streams, session_batch)
        finally:
            self._release_prefetched_children(streams, prefetched)

    async def _translated_batch_locked(
        self,
        streams: SessionApiStreams,
        session_batch: SessionBatch,
        prefetched: dict[str, tuple[ApiSessionReadResponse, ApiSessionState] | None],
    ) -> list[SessionBackendEvent]:
        """The client events of one batch, applied to its Session's state."""
        self._prefetched_children = prefetched
        try:
            return await self._batch_events(streams, session_batch)
        except Exception as exc:
            if self._has_client_consumers():
                self._fail_subscribers(exc)
            else:
                logger.warning(
                    "Failed to process Session API batch for Session %s",
                    self._adapter.session_id,
                    exc_info=True,
                )
            # What the batch numbered is not sent with it.
            self._adapter._hold_undelivered_announcements()
            return []
        finally:
            self._prefetched_children = {}

    @contextmanager
    def _fencing_host_events(self) -> Iterator[None]:
        """Send the Host's events numbered meanwhile after the pump's own, which
        have the lower IDs. Without a client, nothing merges the two.
        """
        if not self._has_client_consumers():
            yield
            return
        host = self._adapter._host_shell
        host.fence = self._adapter._event_id
        try:
            yield
        finally:
            host.fence = None
            host.available.set()

    def _mark_processed_locked(
        self, streams: SessionApiStreams, session_batch: SessionBatch
    ) -> None:
        event_ids = [event.event_id for event in session_batch.batch.events]
        streams.observed(session_batch.session_id, event_ids)
        if session_batch.session_id == self._adapter.session_id:
            self._record_root_observed(event_ids)
            runtime_ids = [
                event.event_id
                for event in session_batch.batch.events
                if not (
                    isinstance(event, VibeExtensionEvent)
                    and event.type in {APPROVAL_SHOWN, NOTICE, _SUBAGENTS_RELIST}
                )
            ]
            if runtime_ids:
                self._last_root_event_id = runtime_ids[-1]
            self._resolve_reads(event_ids)

    def _stream_lost_for_hold(self) -> None:
        """The stream a compaction hold waits on is gone, and its batches with it."""
        if (hold := self._hold) is not None:
            hold.ready.set()

    async def _attach_gate(self) -> None:
        if self._closed or self._gate is None:
            return
        try:
            await self._gate.attach()
        except Exception:
            logger.warning(
                "Could not read the open approvals of Session %s",
                self._adapter.session_id,
                exc_info=True,
            )

    async def _recover_stream(self, *, reset_history: bool) -> None:
        adapter = self._adapter
        async with self._start_lock:
            if self._closed or self._streams is not None:
                return
            cursor = self._last_root_event_id
            if (
                not reset_history
                and cursor is not None
                and adapter.session_id in self._states
            ):
                try:
                    resumed = await self._try_resume_stream(cursor)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.warning(
                        "Could not resume the Session API stream for Session %s",
                        adapter.session_id,
                        exc_info=True,
                    )
                    return
                if resumed and not self._closed:
                    await self._attach_gate()
                return
            try:
                had_existing = adapter.session_id in self._states
                if not had_existing:
                    await self.commands.ensure_open()
                read_seq = self._next_read_seq()
                read, extensions = await self._read(
                    adapter.session_id, HISTORY_PAGE_WINDOW
                )
                await self._install_root_stream_locked(
                    read,
                    extensions,
                    feed_mode="recover" if had_existing else "initial",
                    clear_window=had_existing,
                    update_translated=False,
                    ensure_pump=False,
                    read_seq=read_seq,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "Could not reopen the Session API stream for Session %s",
                    adapter.session_id,
                    exc_info=True,
                )
                return

    async def _try_resume_stream(self, cursor: str) -> bool:
        """Resume from ``cursor`` without re-reading root state.

        A stale cursor gap surfaces on the next ``_pump_one_stream`` iteration
        and falls back to fresh-read recovery there.
        """
        adapter = self._adapter
        new_streams, had_child_error = self._new_streams_with_error_hook()
        closed_mid_resume = False
        already_installed = False
        try:
            await new_streams.start(cursor)
            if self._root_observed:
                new_streams.observed(adapter.session_id, tuple(self._root_observed))
            new_streams.mark_baseline(adapter.session_id, cursor)
            prepared_children = await self._prepare_stream_children(new_streams)
            async with self._batch_lock:
                if self._closed:
                    closed_mid_resume = True
                elif self._streams is not None:
                    already_installed = True
                else:
                    child_callbacks: list[tuple[str, tuple[SessionCallback, ...]]] = []
                    reattached: list[str] = []
                    for (
                        child_id,
                        child_state,
                        callbacks,
                        has_history,
                    ) in prepared_children:
                        was_unfollowed = child_id not in self._states
                        was_pending = child_id in self._pending_wake_children
                        prev = self._commit_child_state_locked(
                            child_id, child_state, has_history=has_history
                        )
                        if was_unfollowed and (prev is not None or was_pending):
                            reattached.append(child_id)
                        adapter._absorb_unloaded_child_usage(child_id, prev)
                        if has_history:
                            self._children_without_history.discard(child_id)
                        else:
                            self._children_without_history.add(child_id)
                        child_callbacks.append((child_id, callbacks))
                    deferred_children_now_needed = (
                        self._reconcile_child_settings_locked(new_streams)
                    )
                    self._streams = new_streams
                    self._pending_reset = False
                    self._resync_child_evictions_locked()
                    if (
                        had_child_error()
                        or deferred_children_now_needed
                        or bool(self._pending_wake_children)
                        or self._child_recovery_needed
                    ):
                        self._schedule_child_recovery()
                    bridge = adapter._tool_bridge
                    if bridge is not None:
                        root_state = self._states.get(adapter.session_id)
                        if root_state is not None:
                            bridge.found_open(
                                adapter.session_id, root_state.open_callbacks()
                            )
                        for child_id, callbacks in child_callbacks:
                            bridge.found_open(child_id, callbacks)
                    self._fan_out_child_summaries_locked(reattached)
                    self._wake_stream_waiters()
        except BaseException:
            await self._close_streams_instance(new_streams)
            raise
        if closed_mid_resume or already_installed:
            await self._close_streams_instance(new_streams)
            return not closed_mid_resume
        return True

    async def _client_events(
        self, subscriber: _SubscriberQueue
    ) -> AsyncIterator[SessionBackendEvent]:
        """Deliver fan-out events and host events for one client subscription."""
        adapter = self._adapter
        added = False
        try:
            async with self._subscriber_lock:
                if subscriber.error is not None:
                    raise subscriber.error
                if subscriber.closed or self._closed:
                    return
                subscriber.pending = False
                if subscriber is self._pending_subscriber:
                    self._pending_subscriber = None
                self._subscribers.append(subscriber)
                added = True
                await adapter._mark_events_subscribed()
            async for event in self._merged_events(subscriber):
                yield event
        finally:
            subscriber.close()
            if added:
                async with self._subscriber_lock:
                    if subscriber in self._subscribers:
                        self._subscribers.remove(subscriber)
                    if not self._subscribers:
                        pending = self._pending_subscriber
                        if pending is None:
                            self._client_window_anchor = None
                        # Nothing will forward what is left, unless a client
                        # about to subscribe has it queued too.
                        await adapter._finish_event_stream(
                            _not_queued_for(
                                pending, subscriber, _events_left(subscriber.queue)
                            )
                        )
                        self._resolve_reads(list(self._pending_reads))
                        self._wake_stream_waiters()

    async def _merged_events(
        self, subscriber: _SubscriberQueue
    ) -> AsyncIterator[SessionBackendEvent]:
        """The subscriber's events and the Host's own, in the order they were numbered.

        The pump queues a batch's events once it numbered them all, so a Host
        event numbered meanwhile waits for them (``_HostShell.fence``).
        """
        adapter = self._adapter
        host = adapter._host_shell
        queue, orders = subscriber.queue, subscriber.orders
        while True:
            # A subscriber's event leaves its queue only to be sent: what a
            # subscription that ends leaves queued goes to `_finish_event_stream`.
            head = orders[0] if orders else None
            if orders and head is None:
                orders.popleft()
                item = queue.get_nowait()
                if item is None:
                    return
                if isinstance(item, BaseException):
                    raise item
                continue
            order = host.queue.first_order()
            if (
                order is not None
                and host.releases(order)
                and (head is None or order < head)
            ):
                yield host.queue.get_nowait()
                await adapter._settle_host_event()
                continue
            if head is not None:
                orders.popleft()
                item = queue.get_nowait()
                if isinstance(item, _FlushBarrier):
                    item.event.set()
                    continue
                yield cast(SessionBackendEvent, item)
                continue
            subscriber.available.clear()
            host.available.clear()
            await _either(subscriber.available, host.available)

    def _acknowledge_dropped(
        self, streams: SessionApiStreams, session_batch: SessionBatch
    ) -> None:
        """Count the live output the Runtime dropped before this batch as published.

        A Turn's end drops its retry events, which a read or a reply may name
        as its bookmark. Such a bookmark is behind this batch, so it takes the
        client event ID from before the batch, and its event is not replayed.
        """
        dropped = session_batch.batch.dropped_event_ids
        if not dropped:
            return
        streams.observed(session_batch.session_id, dropped)
        if session_batch.session_id == self._adapter.session_id:
            self._record_root_observed(dropped)
            self._resolve_reads(dropped)

    def _resolve_reads(
        self, event_ids: Sequence[str], visible: PublicSessionState | None = None
    ) -> None:
        for event_id in event_ids:
            for waiter in self._pending_reads.pop(event_id, ()):
                if not waiter.done():
                    waiter.set_result(
                        visible if visible is not None else self._adapter._event_id
                    )

    async def _read_cursor(
        self,
        event_id: str,
        *,
        target_seq: int | None = None,
        install_before: int | None = None,
    ) -> int | PublicSessionState:
        """The client event ID that covers the API event ``event_id``, or the
        state reads show when a compaction hold went up first.

        It is taken when the stream publishes that event, not later, so a read
        never claims updates it does not include. An event already published
        takes the ID the next root batch began at, or the current ID while
        none has (``_published_cursor``), even once a later read was
        installed; an unknown one then takes the current ID.
        """
        adapter = self._adapter
        install_at_start = (
            self._installed_read_seq if install_before is None else install_before
        )
        while True:
            if (
                not adapter._events_subscribed
                or self._closed
                or self._pump is None
                or self._pump.done()
            ):
                return adapter._event_id
            # A known bookmark keeps its cursor however reads were installed
            # since, a widening subscription's included.
            if event_id in self._root_observed:
                return self._published_cursor(event_id)
            if self._installed_read_seq != install_at_start or (
                target_seq is not None and self._installed_read_seq > target_seq
            ):
                return adapter._event_id
            streams = self._streams
            if streams is None:
                return adapter._event_id
            if streams.is_observed(adapter.session_id, event_id):
                return self._published_cursor(event_id)
            waiter: asyncio.Future[int | PublicSessionState] = (
                asyncio.get_running_loop().create_future()
            )
            self._pending_reads.setdefault(event_id, []).append(waiter)
            try:
                return await waiter
            finally:
                waiters = self._pending_reads.get(event_id)
                if waiters is not None and waiter in waiters:
                    waiters.remove(waiter)
                    if not waiters:
                        self._pending_reads.pop(event_id, None)

    def _notify_feed_batch(
        self, state: ApiSessionState, applied: AppliedBatch, session_batch: SessionBatch
    ) -> None:
        if self._feed is None or session_batch.session_id != self._adapter.session_id:
            return
        self._feed.on_path_batch(state, applied)

    async def _adopt_registered_subagents(
        self, streams: SessionApiStreams, applied: AppliedBatch
    ) -> None:
        if not getattr(streams, "follow_children", True):
            return
        for signal in applied.signals:
            if signal.type == SUBAGENT_REGISTERED:
                child_id = cast(Mapping[str, object], signal.data).get("sessionId")
                if isinstance(child_id, str):
                    await self._adopt_registered_subagent(streams, child_id)

    async def _apply_unsubscribed_batch(
        self,
        streams: SessionApiStreams,
        session_batch: SessionBatch,
        state: ApiSessionState,
        applied: AppliedBatch,
        *,
        root: bool,
    ) -> None:
        changed = [
            change.raw for change in applied.history_changes if change.raw is not None
        ]
        if root:
            await self._adopt_registered_subagents(streams, applied)
            if self.commands.on_target and (
                self._spawn_unlisted or _spawned(session_batch.batch)
            ):
                await self._follow_spawned(streams)
            await self._detect_artifacts(state, changed)
        elif applied.state_changed:
            self._record_child_telemetry(state, changed)
            await self._read_child_metadata([state.session_id])
            self._adapter._child_states[state.session_id] = self._child_public_state(
                state
            )
            await self._detect_artifacts(state, changed)
        await self._wake_targeted_children(streams, session_batch)

    async def _detect_artifacts(
        self, state: ApiSessionState, entries: Sequence[JsonObject]
    ) -> None:
        self._adapter._collect_shell_effects(state.session_id, entries)
        self._adapter._collect_process_effects(
            state.session_id, state.background_processes()
        )
        await self._adapter._drain_pending_shell_effects()

    async def _batch_events(
        self, streams: SessionApiStreams, session_batch: SessionBatch
    ) -> list[SessionBackendEvent]:
        adapter = self._adapter
        state = self._states.get(session_batch.session_id)
        if state is None:
            return []
        self._cancel_child_eviction(session_batch.session_id)
        # A move changes the folder paths are shown from: entries shown before
        # it are shown again from the new one, as a read shows them.
        state.history_projection.set_display_roots(adapter._session_display_roots())
        applied = state.apply(session_batch.batch)
        self._gate_batch(session_batch)
        self._notify_feed_batch(state, applied, session_batch)
        root = session_batch.session_id == adapter.session_id
        if not self._has_client_consumers() or adapter._translated_state is None:
            await self._apply_unsubscribed_batch(
                streams, session_batch, state, applied, root=root
            )
            self._sync_child_eviction_locked(session_batch.session_id)
            return []
        events: list[SessionBackendEvent] = []
        if root:
            # The tool result that settles a question becomes its settled
            # callback in history, often in the batch that resolves it: the
            # resolution's copy goes in first, so that entry reads as delivered.
            for callback in applied.resolved_callbacks:
                if (
                    cast(Mapping[str, Any], callback["detail"]).get("kind")
                    == "user_input"
                ):
                    adapter._merge_callback_entry(callback)
        if applied.state_changed:
            if root:
                previous = adapter._translated_state
                if previous is None:
                    raise RuntimeError("Unified event stream has no translated state")
                translated, current = await self._root_update(state, applied, previous)
                # Only a question's resolution joins the client's history.
                self._question_resolved |= any(
                    cast(Mapping[str, Any], callback["detail"]).get("kind")
                    == "user_input"
                    for callback in applied.resolved_callbacks
                )
            else:
                changed = [
                    change.raw
                    for change in applied.history_changes
                    if change.raw is not None
                ]
                self._record_child_telemetry(state, changed)
                await self._detect_artifacts(state, changed)
                translated, current = await self._child_update(state)
            adapter._translated_state = current
            if root and applied.turn_terminated:
                adapter._settle_configuration_at_turn_end()
            async for backend_event in adapter._with_turn_start_effects(translated):
                events.append(backend_event)
        for kind, callbacks in (
            ("callback_requested", applied.opened_callbacks),
            ("callback_resolved", applied.resolved_callbacks),
        ):
            for callback in callbacks:
                events.extend(
                    adapter._callback_events({"type": kind, "callback": callback}) or []
                )
        if root and self.commands.on_target:
            events.extend(
                self._runtime_notice_events(
                    applied.runtime_notices,
                    model_changed=applied.model_changed,
                    compacted=applied.compacted,
                )
            )
        events.extend(
            await self._closing_events(streams, session_batch, applied.signals)
        )
        self._sync_child_eviction_locked(session_batch.session_id)
        return events

    async def _root_update(
        self,
        state: ApiSessionState,
        applied: AppliedBatch,
        previous: PublicSessionState,
    ) -> tuple[list[SessionBackendEvent], PublicSessionState]:
        adapter = self._adapter
        adapter._record_root_update(_changed_runtime_state(state, applied))
        # Announcements made until it is translated follow its events.
        with adapter._holding_announcements_for_update():
            with adapter._translating_goal_update():
                await adapter._drain_pending_shell_effects()
                # A live update keeps the window it extends, older entries
                # included.
                current = self._read_response(
                    state,
                    has_older=previous.history_before_cursor is not None,
                    live_from=previous,
                ).state
                adapter._track_context_tokens(current)
                current = current.model_copy(
                    update={"history_before_cursor": previous.history_before_cursor}
                )
                read = await adapter._rewind_snapshots.read_ahead(current)
                adapter._rewind_snapshots.observe(current, read)
                current = await adapter._record_unseen_transition(previous, current)
                current = await adapter._observe_goal_turns(previous, current)
                current = await adapter._enrich_auth_turn_failure(previous, current)
            current = _with_settled_callbacks_kept(previous, current)
            return adapter._translate_snapshot_update(
                previous, current, number_held=True
            )

    def _record_child_telemetry(
        self,
        state: ApiSessionState,
        entries: Sequence[JsonObject],
        execution_metadata: Mapping[str, tuple[str | None, int | None, int | None]]
        | None = None,
    ) -> None:
        # A target subagent's models and approvals come with the observations.
        self._adapter._drain_target_observations()
        for entry in entries:
            try:
                self._emit_child_telemetry(state, [entry], execution_metadata)
            except Exception:
                logger.debug("Child telemetry recording failed", exc_info=True)

    def _emit_child_telemetry(
        self,
        state: ApiSessionState,
        entries: Sequence[JsonObject],
        execution_metadata: Mapping[str, tuple[str | None, int | None, int | None]]
        | None,
    ) -> None:
        from vibe.app_server._unified_harness_backend_adapter import (
            _terminal_compaction_effect,
            _terminal_effect_call_id,
            _terminal_tool_effect,
        )

        telemetry = self._child_telemetry.get(state.session_id)
        if telemetry is None:
            return
        adapter = self._adapter
        tools = []
        compactions = []
        for entry in entries:
            telemetry.observe_message(entry)
            tool = _terminal_tool_effect(entry)
            if tool is not None and tool.effect_id not in telemetry.recorded:
                telemetry.recorded.add(tool.effect_id)
                metadata = (
                    execution_metadata.get(tool.effect_id)
                    if execution_metadata is not None
                    else self.commands.transport._take_execution_metadata(
                        state.session_id, tool.effect_id
                    )
                )
                tool, _ = adapter._with_target_approval(state.session_id, entry, tool)
                tools.append((
                    metadata[0]
                    if metadata is not None
                    else adapter._target_model(state.session_id),
                    telemetry.message_id(entry),
                    tool,
                    telemetry.shell.quality(
                        entry, self._adapter._context.permissions.command_environment
                    ),
                ))
            elif (
                self.commands.on_target
                and (call_id := _terminal_effect_call_id(entry)) is not None
            ):
                adapter._target_facts.take_approval(state.session_id, call_id)
            compaction = _terminal_compaction_effect(entry)
            if (
                compaction is not None
                and compaction.checkpoint_id not in telemetry.recorded
            ):
                telemetry.recorded.add(compaction.checkpoint_id)
                metadata = (
                    execution_metadata.get(compaction.checkpoint_id)
                    if execution_metadata is not None
                    else self.commands.transport._take_execution_metadata(
                        state.session_id, compaction.checkpoint_id
                    )
                )
                compaction, reported = adapter._with_target_compaction(compaction)
                if metadata is None and reported is not None:
                    metadata = (
                        None,
                        reported.threshold,
                        reported.context_tokens_before,
                    )
                compactions.append((compaction, metadata))
        if not tools and not compactions:
            return
        parent_id = state.runtime_state().session.parent_session_id
        if parent_id is None:
            return
        session_id = state.session_id
        service = self._adapter._session_telemetry

        for model, message_id, tool, shell in tools:
            if isinstance(model, str) and model:
                service.record_tool_call_finished(
                    **tool.properties(adapter._runtime.skills),
                    agent_profile_name=None,
                    model=model,
                    message_id=message_id,
                    shell_call=shell,
                    session_id=session_id,
                    parent_session_id=parent_id,
                )
        for compaction, metadata in compactions:
            if (
                compaction.trigger == "automatic"
                and metadata is not None
                and metadata[1] is not None
                and metadata[2] is not None
            ):
                service.record_auto_compact_triggered(
                    nb_context_tokens_before=metadata[2],
                    auto_compact_threshold=metadata[1],
                    status="success" if compaction.succeeded else "failure",
                    session_id=session_id,
                    parent_session_id=parent_id,
                )
            if not compaction.succeeded and compaction.reason is not None:
                service.record_compaction_failed(
                    reason=compaction.reason,
                    session_id=session_id,
                    parent_session_id=parent_id,
                )

    async def _child_update(
        self, state: ApiSessionState
    ) -> tuple[list[SessionBackendEvent], PublicSessionState]:
        adapter = self._adapter
        # A subagent's batch follows its model calls: count them while the
        # target runtime's queue still holds them.
        adapter._drain_target_observations()
        await self._read_child_metadata([state.session_id])
        # Read the root state after the awaiting metadata read so any host
        # event published meanwhile (such as a goal notice) is not overwritten.
        root_state = adapter._translated_state
        if root_state is None:
            raise RuntimeError("Unified event stream has no translated state")
        previous = adapter._child_states.get(state.session_id)
        current = self._child_public_state(state)
        child_events: list[SessionBackendEvent] = []
        if previous is not None:
            child_events, current = adapter._child_state_events(previous, current)
        adapter._child_states[state.session_id] = current
        refreshed = adapter._state_with_child_summaries(root_state)
        summary_events, root_state = adapter._child_summary_events(
            root_state, refreshed
        )
        translated = [*child_events, *summary_events]
        if (
            previous is not None
            and previous.retrying != current.retrying
            and current.retrying is not None
        ):
            translated.append(retrying_event(state.session_id, current.retrying))
        goal_events, root_state = await adapter._child_goal_progress(root_state)
        return [*translated, *goal_events], root_state

    async def _signal_events(
        self, streams: SessionApiStreams, session_id: str, signal: VibeExtensionEvent
    ) -> list[SessionBackendEvent]:
        """Client events for a ``vibe.*`` item that carries no state."""
        adapter = self._adapter
        root = session_id == adapter.session_id
        data = cast(Mapping[str, object], signal.data)
        events: list[SessionBackendEvent] = []
        if signal.type == NOTICE and root:
            adapter._note_refusal(data)
            events.append(adapter._notice_event({**data, "type": "notice"}))
        elif signal.type == AUTHORIZATION_REQUIRED:
            authorization = await adapter._authorization_event(
                data, session_id=session_id
            )
            if authorization is not None:
                events.append(authorization)
        elif signal.type == TOOL_CLASSIFICATION:
            adapter._emit_classification_telemetry(data)
        elif signal.type == TOOL_GATE:
            adapter._record_gate(session_id, data)
        elif signal.type == SUBAGENT_REGISTERED and root:
            child_id = data.get("sessionId")
            if isinstance(child_id, str):
                events.extend(await self._adopt_registered_subagent(streams, child_id))
        return events

    async def _closing_events(
        self,
        streams: SessionApiStreams,
        session_batch: SessionBatch,
        signals: Sequence[VibeExtensionEvent],
    ) -> list[SessionBackendEvent]:
        """The client events a batch ends with: its ``vibe.*`` items', then
        those of the subagents a target Session's spawn in it started.
        """
        events: list[SessionBackendEvent] = []
        for signal in signals:
            events.extend(
                await self._signal_events(streams, session_batch.session_id, signal)
            )
        if (
            session_batch.session_id == self._adapter.session_id
            and self.commands.on_target
            and (self._spawn_unlisted or _spawned(session_batch.batch))
        ):
            events.extend(await self._follow_spawned(streams))
        events.extend(await self._wake_targeted_children(streams, session_batch))
        return events

    async def _follow_spawned(
        self, streams: SessionApiStreams
    ) -> list[SessionBackendEvent]:
        """Follow the subagents a target Session's spawn started.

        The Session API has no event for a new subagent: the root's history
        has the spawn's result, and ``subagents/list`` lists the subagent once
        that result completes. So the root's subagents are listed after each
        successful spawn result, and again when that list, or following one of
        them, fails: at the next root batch, or ``_relist_later``'s.
        """
        if not getattr(streams, "follow_children", True):
            return []
        try:
            child_ids = await streams.unfollowed_children()
        except Exception as exc:
            self._relist_later(
                exc,
                "Could not list the subagents of Session %s",
                self._adapter.session_id,
            )
            return []
        self._spawn_unlisted = False
        events: list[SessionBackendEvent] = []
        for child_id in child_ids:
            try:
                events.extend(await self._subagent_registered(streams, child_id))
            except Exception as exc:
                # Not followed (see ``add_child``): listed again later.
                self._relist_later(
                    exc, "Could not follow subagent Session %s", child_id
                )
        if not self._spawn_unlisted:
            self._relist_delay = STREAM_RETRY_SECONDS
            self._relist_failures.clear()
            if self._relist is not None:
                self._relist.cancel()
                self._relist = None
        return events

    def _relist_later(self, error: Exception, failure: str, session_id: str) -> None:
        """Log ``failure`` and list the root's subagents again after a delay,
        from a root batch of the app server's own: the root may send none for
        long, such as while its model waits for the subagent it just started,
        which then could not get its approvals answered. The delay doubles
        while that fails, up to ``RELIST_SECONDS``, as a subagent wait's list
        retries do; a Session's failure is a warning only when it changed.
        """
        described = f"{type(error).__name__}: {error}"
        repeated = self._relist_failures.get(session_id) == described
        self._relist_failures[session_id] = described
        logger.log(
            logging.DEBUG if repeated else logging.WARNING,
            failure,
            session_id,
            exc_info=error,
        )
        self._spawn_unlisted = True
        if self._closed or self._relist is not None:
            return
        delay = self._relist_delay
        self._relist_delay = min(delay * 2, RELIST_SECONDS)
        root_id = self._adapter.session_id

        def relist() -> None:
            self._relist = None
            streams = self._streams
            if self._closed or streams is None:
                return
            streams.add(
                SessionBatch(
                    root_id,
                    StreamBatch(
                        events=(
                            VibeExtensionEvent(
                                event_id=f"{uuid4()}:{_SUBAGENTS_RELIST}",
                                emitted_at=now_ms(),
                                session_id=root_id,
                                type=_SUBAGENTS_RELIST,
                                data={},
                            ),
                        )
                    ),
                )
            )

        self._relist = asyncio.get_running_loop().call_later(delay, relist)

    async def _adopt_registered_subagent(
        self, streams: SessionApiStreams, child_id: str
    ) -> list[SessionBackendEvent]:
        try:
            return await self._subagent_registered(streams, child_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "Could not open registered subagent Session %s; retrying",
                child_id,
                exc_info=True,
            )
            self._schedule_child_recovery()
            return []

    async def _subagent_registered(
        self, streams: SessionApiStreams, child_id: str
    ) -> list[SessionBackendEvent]:
        """Follow a subagent the root just started.

        Its stream starts after the read, so the callbacks the read finds open
        are sent from the read.
        """
        if child_id in self._prefetched_children:
            prepared = self._prefetched_children.pop(child_id)
            if prepared is None:
                return []
            child_read, child_state = prepared
            return self._commit_adopted_child_locked(
                streams, child_id, child_read, child_state
            )
        adapter = self._adapter
        previous_child_state = adapter._child_states.get(child_id)
        previous_listing = adapter._child_listings.get(child_id)
        adopted_in_callback = False

        async def adopt(child_read: SessionRead) -> None:
            nonlocal adopted_in_callback
            try:
                await adapter._event_id_ceilings.load(child_id)
                await self._adopt_child(child_id, *child_read)
                adopted_in_callback = True
            except BaseException:
                # Not followed: a later call reads and adopts it again.
                self._rollback_child_state_locked(
                    child_id, previous_child_state, previous_listing
                )
                raise

        child_read = await streams.add_child(child_id, adopt)
        if child_read is None:
            if adopted_in_callback:
                self._rollback_child_state_locked(
                    child_id, previous_child_state, previous_listing
                )
            return []
        child_state = self._states.get(child_id)
        if child_state is None:
            return []
        adapter._absorb_unloaded_child_usage(child_id, previous_listing)
        if child_read[0].state.history is not None:
            self._children_without_history.discard(child_id)
        else:
            self._children_without_history.add(child_id)
        streams.mark_baseline(child_id, child_read[0].last_event_id)
        events = self._emit_adopted_child_events_locked(
            child_id,
            child_read[0],
            child_state,
            reattached=previous_listing is not None,
        )
        if (
            previous_listing is not None
            and adapter._translated_state is not None
            and self._has_client_consumers()
        ):
            goal_events, adapter._translated_state = await adapter._child_goal_progress(
                adapter._translated_state
            )
            events.extend(goal_events)
        self._gate_open_approvals(child_id, child_read[0])
        self._sync_child_eviction_locked(child_id)
        return events

    def _resolve_child_path(self, caller_id: str, target: str) -> str | None:
        identities = self._adapter._child_identities
        if not target.startswith("/"):
            caller = identities.get(caller_id)
            base = (
                "/root"
                if caller_id == self._adapter.session_id
                else (caller.resolved_path() if caller else None)
            )
            if not base:
                return None
            target = f"{base}/{target}"
        path = posixpath.normpath(target)
        return next(
            (cid for cid, i in identities.items() if i.resolved_path() == path), None
        )

    async def _wake_targeted_children(
        self, streams: SessionApiStreams, session_batch: SessionBatch
    ) -> list[SessionBackendEvent]:
        if not getattr(streams, "follow_children", False):
            return []
        caller_id, relisted = session_batch.session_id, False
        events: list[SessionBackendEvent] = []
        for item in session_batch.batch.events:
            if not isinstance(item, Event) or not isinstance(
                item.payload, HistoryEntryAddedEvent | HistoryEntryCompletedEvent
            ):
                continue
            entry = item.payload.entry
            if (
                not isinstance(entry, ToolCallHistoryEntry | ToolResultHistoryEntry)
                or entry.name not in _CHILD_WAKE_TOOLS
            ):
                continue
            from_result = isinstance(entry, ToolResultHistoryEntry)
            if from_result:
                if (
                    not isinstance(item.payload, HistoryEntryCompletedEvent)
                    or entry.error is not None
                ):
                    continue
                caller = self._states.get(caller_id)
                call = (
                    caller.history_projection.tool_call(entry.tool_call_id)
                    if caller is not None
                    else None
                )
            else:
                call = entry
            args = (
                call.arguments if call and isinstance(call.arguments, Mapping) else {}
            )
            raw = args.get("agent_path") or args.get("agentPath") or args.get("name")
            if isinstance(raw, str) and (target := raw.strip()):
                child_id = self._resolve_child_path(caller_id, target)
                if child_id is None and not relisted:
                    relisted = True
                    with suppress(Exception):
                        await streams.list_subagents()
                    child_id = self._resolve_child_path(caller_id, target)
                if child_id:
                    if child_id not in self._states:
                        events.extend(
                            await self._adopt_registered_subagent(streams, child_id)
                        )
                    else:
                        self._sync_child_eviction_locked(child_id)
            if from_result:
                events.extend(await self._follow_spawned(streams))
        return events

    def _fan_out_child_summaries_locked(
        self, reattached: Sequence[str] = (), streams: SessionApiStreams | None = None
    ) -> None:
        if self._closed or (streams is not None and self._streams is not streams):
            return
        if events := self._refresh_child_summary_events_locked(reattached):
            self._fan_out(events)

    def _refresh_child_summary_events_locked(
        self, reattached: Sequence[str] = ()
    ) -> list[SessionBackendEvent]:
        adapter = self._adapter
        previous = adapter._translated_state
        if previous is None or not self._has_client_consumers():
            return []
        current = adapter._state_with_child_summaries(previous)
        translated, current = adapter._child_summary_events(previous, current)
        adapter._translated_state = current
        for child_id in reattached:
            if (state := adapter._child_states.get(child_id)) is not None:
                state = state.model_copy(update={"event_id": state.event_id + 1})
                adapter._child_states[child_id] = state
                translated.append(replace(snapshot_event(state), child_session=True))
        return translated

    def _emit_adopted_child_events_locked(
        self,
        child_id: str,
        child_read: ApiSessionReadResponse,
        child_state: ApiSessionState,
        *,
        reattached: bool = False,
    ) -> list[SessionBackendEvent]:
        adapter = self._adapter
        if adapter._tool_bridge is not None:
            adapter._tool_bridge.found_open(child_id, child_read.state.active_callbacks)
        if adapter._translated_state is None or not self._has_client_consumers():
            return []
        ids = (child_id,) if reattached else ()
        translated = self._refresh_child_summary_events_locked(ids)
        for callback in child_state.open_callback_entries():
            translated.extend(
                adapter._callback_events({
                    "type": "callback_requested",
                    "callback": callback,
                })
                or []
            )
        return translated


def _undeclared_agent_type(agent_type: str) -> PermissionResolver:
    """Refuse every checked call of a subagent whose agent type is unknown."""
    from mistralai_vibe_local_harness.vibe._permissions import PermissionOutcome

    async def refuse(builtin: str, arguments: Mapping[str, Any]) -> PermissionOutcome:
        return PermissionOutcome(
            decision="deny",
            reason=(
                f"Agent type '{agent_type}' is not declared by the agents "
                "folders: its tool rules are unknown"
            ),
        )

    return refuse


def _profile_resolvers(
    declared: SessionPluginProjection,
) -> dict[str, PermissionResolver]:
    """The resolver each declared agent type's subagents' calls go through, as
    on a local Session: its profile's rules within the Session's, and nothing
    its tool ceiling denies.
    """
    from vibe.app_server._subagent_permissions import within_ceiling

    resolvers = declared.agent_permission_resolvers
    return {
        profile.agent_type: within_ceiling(
            profile.agent_type, profile.tool_ceiling, resolver
        )
        for profile in declared.agent_profiles
        if (resolver := resolvers.get(profile.agent_type)) is not None
    }


def _changed_runtime_state(
    state: ApiSessionState, applied: AppliedBatch
) -> HarnessPublicSessionState:
    """The Runtime-format state with only the history entries ``applied`` changed."""
    runtime = state.runtime_state()
    return runtime.model_copy(
        update={
            "history": runtime.history.model_copy(
                update={
                    "entries": [
                        change.raw
                        for change in applied.history_changes
                        if change.raw is not None
                    ]
                }
            )
        }
    )


def _spawned(batch: StreamBatch) -> bool:
    """Whether ``batch`` completes the result of a subagent spawn that
    succeeded: a failed one (a name already taken) leaves no running subagent
    to follow.
    """
    return any(
        isinstance(
            payload := getattr(item, "payload", None), HistoryEntryCompletedEvent
        )
        and isinstance(payload.entry, ToolResultHistoryEntry)
        and payload.entry.name == SPAWN_TOOL
        and payload.entry.error is None
        for item in batch.events
    )


def _window_anchor(
    history: Sequence[PublicHistoryEntry], history_limit: int
) -> tuple[str, bool] | None:
    if len(history) <= history_limit:
        return None
    if history_limit <= 0:
        return (history[-1].id, False)
    return (history[-history_limit].id, True)


def _text_size(value: object) -> int:
    """About how many bytes ``value`` takes as JSON, from its keys' and
    strings' UTF-8 lengths: an ASCII text is measured without being encoded.
    """
    size = 0
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            size += len(item) if item.isascii() else len(item.encode())
        elif isinstance(item, bytes):
            size += len(item)
        elif isinstance(item, BaseModel):
            pending.extend(item.__dict__.values())
            if item.__pydantic_extra__:
                pending.append(item.__pydantic_extra__)
        elif isinstance(item, Mapping):
            mapping = cast(Mapping[object, object], item)
            pending.extend(mapping.keys())
            pending.extend(mapping.values())
        elif isinstance(item, list | tuple):
            pending.extend(cast(Sequence[object], item))
        else:
            size += 8
    return size


def _text_bytes(items: Sequence[HistoryEntry]) -> int:
    return sum(_text_size(item) for item in items)


def _window_full(history: Sequence[PublicHistoryEntry]) -> bool:
    size = 0
    for entry in reversed(history):
        size += _text_size(entry)
        if size >= WINDOW_MAX_BYTES:
            return True
    return False


def _lone_results(items: Sequence[HistoryEntry]) -> list[ToolResultHistoryEntry]:
    """The results in ``items`` with no call before them in it.

    A provider may reuse a call ID, so a call matches only the results after it.
    """
    called: set[str] = set()
    lone: list[ToolResultHistoryEntry] = []
    for entry in sorted(items, key=lambda item: item.index):
        if isinstance(entry, ToolCallHistoryEntry):
            called.add(str(entry.tool_call_id))
        elif (
            isinstance(entry, ToolResultHistoryEntry)
            and str(entry.tool_call_id) not in called
        ):
            lone.append(entry)
    return lone


def _without_lone_results(
    page: Page[HistoryEntry], older_cursor: str | None
) -> Page[HistoryEntry]:
    """``page`` without the results whose calls it lacks, which show nothing.
    A page without an older cursor, or with nothing else to show, is kept as
    read. The page keeps its own cursor: it says older entries exist only
    when the read did not reach the start of the history.
    """
    if older_cursor is None:
        return page
    lone = {id(entry) for entry in _lone_results(page.items)}
    if not lone:
        return page
    shown = [entry for entry in page.items if id(entry) not in lone]
    if all(isinstance(entry, ToolResultHistoryEntry) for entry in shown):
        return page
    return page.model_copy(update={"items": shown})


def _stamped(read: ApiSessionReadResponse, epoch: int) -> ApiSessionReadResponse:
    """``read``, stamped with the history generation it was taken in."""
    return StampedRead.model_construct(
        _fields_set=read.model_fields_set,
        **{name: getattr(read, name) for name in type(read).model_fields},
        history_epoch=epoch,
    )


def _within_bytes(
    page: Page[HistoryEntry],
    max_bytes: int,
    older_cursor: str | None,
    keep_lone_results: bool = False,
) -> Page[HistoryEntry]:
    """``page``, down to the newest entries that reach ``max_bytes`` with the
    calls of the results they hold; ``older_cursor`` then says older entries
    exist. Unless ``keep_lone_results``, results whose calls the page lacks are left out first
    (``_without_lone_results``). A page without an older cursor is kept whole.
    """
    if older_cursor is None:
        return page
    if not keep_lone_results:
        page = _without_lone_results(page, older_cursor)
    newest_first = sorted(page.items, key=lambda entry: entry.index, reverse=True)
    size = 0
    waiting: set[str] = set()
    fallback: int | None = None
    shows_an_entry = False
    cut: int | None = None
    for kept, entry in enumerate(newest_first, start=1):
        size += _text_size(entry)
        if isinstance(entry, ToolResultHistoryEntry):
            waiting.add(str(entry.tool_call_id))
        else:
            shows_an_entry = True
            if isinstance(entry, ToolCallHistoryEntry):
                waiting.discard(str(entry.tool_call_id))
        if size < max_bytes:
            continue
        if not waiting:
            cut = kept
            break
        if fallback is None and shows_an_entry:
            fallback = kept
    cut = cut or fallback
    if cut is None or cut == len(newest_first):
        return page
    keep = {id(item) for item in newest_first[:cut]}
    return page.model_copy(
        update={
            "items": [item for item in page.items if id(item) in keep],
            "next_cursor": older_cursor,
        }
    )


async def _with_calls_of_results(
    history_page: Callable[[str, ApiPageRequest], Awaitable[Page[HistoryEntry]]],
    session_id: str,
    page: Page[HistoryEntry],
    spill: list[HistoryEntry],
    spill_cursor: str | None,
) -> Page[HistoryEntry]:
    """``page``, extended down to the calls of the results it holds.

    The count cut keeps the newest entries, and parallel calls come before
    all their results: a cut among the calls would keep a result without
    its call, which projects to nothing and, as the next page starts at the
    oldest entry kept, is on no page. ``spill`` is what the reads brought
    past the cut, newest first, and ``spill_cursor`` the cursor before it;
    the page takes entries from it, and reads on in at most
    ``_CALL_SEARCH_READS`` reads, until no result lacks its call. A result
    whose call those reads do not reach stays without it, and does not stop
    the page from taking the calls of the other results that are in reach. A page that ends at
    the start of the history keeps no older cursor.
    """
    searches = 0
    while page.next_cursor is not None and (lone := _lone_results(page.items)):
        called = {str(entry.tool_call_id) for entry in lone}
        take = _entries_down_to_calls(spill, called)
        if take is None and (spill_cursor is None or searches >= _CALL_SEARCH_READS):
            reached = called & {
                str(entry.tool_call_id)
                for entry in spill
                if isinstance(entry, ToolCallHistoryEntry)
            }
            take = _entries_down_to_calls(spill, reached) if reached else None
            if take is None:
                break
        if take is None:
            searches += 1
            older = await history_page(
                session_id,
                ApiPageRequest(
                    limit=max(2 * len(lone), _WINDOW_FIRST_READ),
                    direction="backward",
                    cursor=spill_cursor,
                ),
            )
            spill = [
                *spill,
                *sorted(older.items, key=lambda entry: entry.index, reverse=True),
            ]
            spill_cursor = older.next_cursor
            continue
        page = page.model_copy(update={"items": [*page.items, *spill[:take]]})
        spill = spill[take:]
    if not spill and spill_cursor is None and page.next_cursor is not None:
        return page.model_copy(update={"next_cursor": None})
    return page


async def _with_results_of_calls(
    history_page: Callable[[str, ApiPageRequest], Awaitable[Page[HistoryEntry]]],
    session_id: str,
    page: Page[HistoryEntry],
    position: str,
) -> Page[HistoryEntry]:
    """``page``, with the results of its calls that lie at or after ``position``.

    ``position`` is the first entry the page does not hold, and a window that
    starts there holds the results of parallel calls whose earlier siblings
    are on this page: a call is shown with its result, so the page reads
    forward from ``position`` for those results, each read twice as long as
    the one before, in at most ``_FORWARD_RESULT_READS`` reads, and not past
    the Turns of those calls: a result answers the call of its own Turn only.
    A call whose result those reads do not reach stays without it. The call a
    window starts inside of (an entry that shows as several) is completed too:
    its later slot then shows on the window and on the page, and a client keeps
    one entry per ID, where leaving it apart would lose its first slot.
    """
    waiting = {
        str(entry.tool_call_id): entry.turn_id
        for entry in _calls_without_results(page.items)
    }
    items = list(page.items)
    cursor: str | None = position
    limit = max(2 * len(waiting), _WINDOW_FIRST_READ)
    for _ in range(_FORWARD_RESULT_READS):
        if not waiting or cursor is None:
            break
        newer = await history_page(
            session_id, ApiPageRequest(limit=limit, direction="forward", cursor=cursor)
        )
        for entry in newer.items:
            if (
                isinstance(entry, ToolResultHistoryEntry)
                and str(entry.tool_call_id) in waiting
                and waiting[str(entry.tool_call_id)] == entry.turn_id
            ):
                del waiting[str(entry.tool_call_id)]
                items.append(entry)
        cursor = newer.next_cursor
        limit *= 2
        turns = set(waiting.values())
        if None not in turns and any(
            entry.turn_id is not None and entry.turn_id not in turns
            for entry in newer.items
        ):
            break
    return page.model_copy(update={"items": items})


def _calls_without_results(items: Sequence[HistoryEntry]) -> list[ToolCallHistoryEntry]:
    """The calls in ``items`` with no result after them in it."""
    waiting: dict[str, ToolCallHistoryEntry] = {}
    for entry in sorted(items, key=lambda item: item.index):
        if isinstance(entry, ToolCallHistoryEntry):
            waiting[str(entry.tool_call_id)] = entry
        elif isinstance(entry, ToolResultHistoryEntry):
            waiting.pop(str(entry.tool_call_id), None)
    return list(waiting.values())


def _entries_down_to_calls(
    newest_first: Sequence[HistoryEntry], called: set[str]
) -> int | None:
    """How many of ``newest_first`` reach the oldest call a result in ``called``
    waits for; None when one of those calls is not among them.
    """
    waiting = set(called)
    for count, entry in enumerate(newest_first, start=1):
        if isinstance(entry, ToolCallHistoryEntry):
            waiting.discard(str(entry.tool_call_id))
            if not waiting:
                return count
    return None


def _counted_entries(items: Sequence[HistoryEntry]) -> int:
    """How many entries the direct path counts in ``items``.

    A tool result is part of its call's entry there.
    """
    return sum(not isinstance(entry, ToolResultHistoryEntry) for entry in items)


def _latest_entries(items: Sequence[HistoryEntry], limit: int) -> list[HistoryEntry]:
    """``items``, newest first, down to the ``limit``-th entry the direct path counts."""
    newest_first = sorted(items, key=lambda entry: entry.index, reverse=True)
    counted = 0
    for position, entry in enumerate(newest_first):
        if isinstance(entry, ToolResultHistoryEntry):
            continue
        counted += 1
        if counted == limit:
            return newest_first[: position + 1]
    return newest_first


def _split_at_limit(
    items: Sequence[HistoryEntry], limit: int
) -> tuple[list[HistoryEntry], list[HistoryEntry]]:
    """``items`` cut at the ``limit``-th entry the direct path counts
    (``_latest_entries``), and what the cut left out, newest first.
    """
    kept = _latest_entries(items, limit)
    kept_ids = {id(entry) for entry in kept}
    left_out = sorted(
        (entry for entry in items if id(entry) not in kept_ids),
        key=lambda entry: entry.index,
        reverse=True,
    )
    return kept, left_out


def _with_older_history(
    live: PublicSessionState, wide: PublicSessionState | ApiHistoryWindow
) -> PublicSessionState:
    """Fill only the prefix before the live window's first entry."""
    if live.history_before_cursor is None or not live.history:
        return live
    before = live.history[0].id
    history = wide.history or []
    for index, entry in enumerate(history):
        if entry.id == before:
            return live.model_copy(
                update={
                    "history": [*history[:index], *(live.history or [])],
                    "history_before_cursor": wide.history_before_cursor,
                }
            )
    # The live window already reaches further back than the wide read.
    return live


def _from_window_start(
    live: PublicSessionState, window: PublicSessionState
) -> PublicSessionState:
    """``live`` from ``window``'s first entry on, with its older-history cursor."""
    if not window.history:
        return live
    start = window.history[0].id
    for index, entry in enumerate(live.history or []):
        if entry.id == start:
            return live.model_copy(
                update={
                    "history": (live.history or [])[index:],
                    "history_before_cursor": window.history_before_cursor,
                }
            )
    return _with_older_history(live, window)


def _split_before(
    batch: SessionBatch, index: int
) -> tuple[list[SessionBatch], SessionBatch]:
    """The items of ``batch`` before ``index``, if any, and the rest, as batches.

    The dropped IDs are behind the first item, so they go with the first part.
    """
    if not index:
        return [], batch
    items = batch.batch.events
    return [
        SessionBatch(
            batch.session_id,
            StreamBatch(
                events=items[:index], dropped_event_ids=batch.batch.dropped_event_ids
            ),
        )
    ], SessionBatch(batch.session_id, StreamBatch(events=items[index:]))


def _with_settled_callbacks_kept(
    previous: PublicSessionState, current: PublicSessionState
) -> PublicSessionState:
    """``current``, with each callback the client already has as settled kept as sent.

    The Runtime keeps a settled question in history, so it arrives again as a
    history entry after its resolution was sent. The resolution's copy was
    rebuilt from the API callback and differs in its opening time; a client
    refuses any change to a completed entry, so the copy it has stays.
    """
    previous_history = previous.history or []
    current_history = current.history or []
    # The shared prefix is already the client's own copies.
    start = unchanged_prefix(previous_history, current_history)
    settled = {
        entry.id: entry
        for entry in previous_history[start:]
        if _is_settled_callback(entry)
    }
    if not settled or not current_history:
        return current
    history = [
        *current_history[:start],
        *(settled.get(entry.id, entry) for entry in current_history[start:]),
    ]
    return current.model_copy(update={"history": history})


def _with_final_answers(
    current: PublicSessionState, state: ApiSessionState
) -> PublicSessionState:
    """``current``, with each Turn's final answer taken from the Session API.

    Vibe's Turn is built in the Runtime's format, which has no answer: the
    answer comes from the API's termination, which the local runtime fills only
    with stated reasons.
    """
    if not current.turns:
        return current
    turns = [
        turn.model_copy(update={"final_answer": answer})
        if (answer := state.final_answer_of(turn.id)) is not None
        else turn
        for turn in current.turns
    ]
    return current.model_copy(update={"turns": turns})


def _is_settled_callback(entry: PublicHistoryEntry) -> bool:
    return (
        isinstance(entry, PublicCallbackEntry)
        and entry.generation_status is PublicEntryGenerationStatus.COMPLETED
    )


async def _either(first: asyncio.Event, second: asyncio.Event) -> None:
    """Return once either event is set."""
    waits = [asyncio.ensure_future(first.wait()), asyncio.ensure_future(second.wait())]
    try:
        await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for wait in waits:
            wait.cancel()
        await asyncio.gather(*waits, return_exceptions=True)


def _events_left(
    queue: asyncio.Queue[SessionBackendEvent | BaseException | _FlushBarrier | None],
) -> list[SessionBackendEvent]:
    """What a client's queue still holds once its subscription ended."""
    left: list[SessionBackendEvent] = []
    while not queue.empty():
        item = queue.get_nowait()
        if isinstance(item, SessionBackendEvent):
            left.append(item)
    return left


def _not_queued_for(
    pending: _SubscriberQueue | None,
    ended: _SubscriberQueue,
    left: list[SessionBackendEvent],
) -> list[SessionBackendEvent]:
    """The events ``left`` in ``ended``'s queue that ``pending`` has not
    queued: those fanned out before its first one. Its snapshot may already
    cover their IDs, so it would never ask for them again.

    ``left`` are the last events ``ended`` took, fanned out one after the
    other up to its last one; it may have been closed before ``pending`` took
    its first.
    """
    if pending is None or pending.first_number is None or ended.last_number is None:
        return left
    first_left = ended.last_number - len(left) + 1
    return left[: max(0, pending.first_number - first_left)]


__all__ = ["SessionApiPath"]
