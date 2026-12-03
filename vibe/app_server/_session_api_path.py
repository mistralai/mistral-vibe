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
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
import logging
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from pydantic import JsonValue, TypeAdapter

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    CallbackOpenedEvent,
    CallbackResolvedEvent,
    ClientToolCallback,
    HistoryEntry,
    HistoryEntryCompletedEvent,
    Page,
    PageRequest as ApiPageRequest,
    ToolResultHistoryEntry,
    TreeCallback,
    TurnState,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    CallbacksTreeParams,
    CallbacksTreeResponse,
    EventsReadParams,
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
from vibe.app_server._harness_errors import harness_call
from vibe.app_server._provided_tools import USER_QUESTION
from vibe.app_server._session_api_commands import SessionApiCommands
from vibe.app_server._session_api_follower import SessionApiFeed
from vibe.app_server._session_api_projection import (
    ApiHistoryProjection,
    ReadProjections,
    may_be_question,
    question_callback_id,
)
from vibe.app_server._session_api_session import (
    ApiSessionState,
    AppliedBatch,
    context_reading,
    context_size,
    final_answer,
    runtime_turn,
)
from vibe.app_server._session_api_streams import (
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
    SessionBackendEvent,
    SessionBackendResult,
    SessionEventSubscription,
)
from vibe.app_server._session_projection import (
    HISTORY_PAGE_WINDOW,
    ProjectedHistory,
    public_turn,
    retrying_event,
    turns_from_history,
    with_app_server_entries,
    with_callbacks_in_history,
)
from vibe.app_server._time import now_ms
from vibe.app_server._unified_history_projection import (
    with_approval_display,
    with_available_path_scopes,
)
from vibe.app_server.approvals import ApprovalGate, ApprovalLine, SessionMode
from vibe.app_server.approvals._rules import ResolverApprovalRules
from vibe.app_server.approvals._tools import ToolMode
from vibe.app_server.approvals.policy import ConversationFacts
from vibe.app_server.approvals.session_api import open_approval
from vibe.app_server.events import unchanged_prefix
from vibe.app_server.models import (
    ApprovalCallbackOutput,
    PublicCallbackEntry,
    PublicEntryGenerationStatus,
    PublicHistoryEntry,
    PublicSessionState,
    PublicTurn,
    validate_history_entry,
)
from vibe.app_server.protocol import (
    SessionCompactParams,
    SessionCompactResponse,
    SessionReadParams,
    SessionReadResponse,
)

if TYPE_CHECKING:
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
        _ShellTelemetry,
    )

logger = logging.getLogger(__name__)

_CALLBACK_READ_ATTEMPTS = 20
_SPAWN_TOOL = "agents.spawn"
"""The program call that starts a subagent, as the root's history names it."""
_CALLBACK_READ_WAIT_SECONDS = 0.05
"""How long a read waits for a callback the Runtime lists but has not published."""

_HARNESS_TURN: TypeAdapter[HarnessPublicTurn] = TypeAdapter(HarnessPublicTurn)
_SUBAGENTS_RELIST = "vibe.subagents_relist"
"""The app server's own root batch that lists a target Session's subagents
again; it never leaves the app server."""


@dataclass(frozen=True, slots=True)
class ApiHistoryWindow:
    """The root's latest public history entries, and the cursor to older ones."""

    history: list[PublicHistoryEntry]
    history_before_cursor: str | None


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


class SessionApiPath:
    """The Session API side of one root Session's adapter."""

    def __init__(
        self, adapter: UnifiedHarnessBackendAdapter, commands: SessionApiCommands
    ) -> None:
        self._adapter = adapter
        self.commands = commands
        self._streams: SessionApiStreams | None = None
        self._states: dict[str, ApiSessionState] = {}
        self._child_telemetry: dict[str, _ChildTelemetry] = {}
        self._event_floor_raised = False
        # Cleared while a compaction reply is on its way, so the client gets
        # the reply before the compaction's updates.
        self._events_released = asyncio.Event()
        self._events_released.set()
        # Client events of batches translated before the compaction reply, by
        # Session API event ID; the stream yields them unchanged later.
        self._pretranslated: dict[str, list[SessionBackendEvent]] = {}
        # Reads waiting for their bookmark to be published, by API event ID.
        # Each gets the client event ID current when that event went out.
        self._pending_reads: dict[str, list[asyncio.Future[int]]] = {}
        # The root's last live history with its MCP app routes linked, and
        # the projection it came from: an update links only what changed.
        self._linked: tuple[ApiHistoryProjection | None, list[PublicHistoryEntry]] = (
            None,
            [],
        )
        # Whether a root question was resolved since the last live update: the
        # client then holds the resolution's copy, which the next update links.
        self._question_resolved = False
        # Set when the approval gate decides approvals; it starts with the first
        # event stream.
        self._approvals = (
            ApprovalPrompts(self._show_approval)
            if commands.approvals is not None
            else None
        )
        self._gate: ApprovalGate | None = None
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
        self._read_projections = ReadProjections()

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
        includes.
        """
        adapter = self._adapter
        await self.commands.ensure_open()
        if not self._event_floor_raised:
            await self._raise_event_floor()
        read, extensions = await self._read(adapter.session_id, params.history_limit)
        cursor = await self._read_cursor(read.last_event_id)
        context_usage, reading_kept, reading_position = self._followed_context_usage()
        state = ApiSessionState(
            adapter.session_id,
            adapter._session_display_roots(),
            context_usage=context_usage,
            reading_kept=reading_kept,
            reading_position=reading_position,
            approvals=self._approvals,
            read_projections=self._read_projections,
        )
        await asyncio.to_thread(state.reset, read, extensions)
        response = self._read_response(state, read, event_id=cursor)
        return response.model_copy(
            update={"state": adapter._state_with_child_summaries(response.state)}
        )

    async def subscribe(self, params: SessionReadParams) -> SessionEventSubscription:
        """Open the root's Session API stream and its subagents' streams.

        The starting state comes from ``session/read`` and ``vibe/session/read``
        taken at the same moment; the streams follow from that read's bookmark.

        The client event IDs start from the adapter's event floor, as on the
        direct path. The API's bookmarks are opaque and restart when the
        Session opens again, so they cannot keep the numbering above what a
        client saw from an earlier attachment.
        """
        adapter = self._adapter
        await self.commands.ensure_open()
        await self._raise_event_floor()
        read, extensions = await self._read(adapter.session_id, params.history_limit)
        context_usage, reading_kept, reading_position = self._followed_context_usage()
        state = ApiSessionState(
            adapter.session_id,
            adapter._session_display_roots(),
            context_usage=context_usage,
            reading_kept=reading_kept,
            reading_position=reading_position,
            approvals=self._approvals,
            read_projections=self._read_projections,
        )
        await asyncio.to_thread(state.reset, read, extensions)
        self._states = {adapter.session_id: state}
        adapter._publish_startup_notices()
        runtime = self._runtime_state(state)
        adapter._seed_tool_telemetry(runtime)
        adapter._seed_artifact_effects(runtime)
        snapshot = self._read_response(state, read)
        adapter._seed_stats(snapshot.state)
        adapter._track_context_tokens(snapshot.state)
        streams = SessionApiStreams(self.commands.transport)
        await streams.start(read.last_event_id)
        streams.mark_baseline(adapter.session_id, read.last_event_id)
        self._streams = streams
        for child_id, (child_read, child_extensions) in streams.child_reads().items():
            await adapter._event_id_ceilings.load(child_id)
            await self._adopt_child(child_id, child_read, child_extensions)
            streams.mark_baseline(child_id, child_read.last_event_id)
        adapter._hold_open_callbacks(
            raw
            for open_state in self._states.values()
            for raw in open_state.open_callback_entries()
        )
        await self._start_gate()
        snapshot = snapshot.model_copy(
            update={"state": adapter._state_with_child_summaries(snapshot.state)}
        )
        snapshot = snapshot.model_copy(
            update={"state": await adapter._settle_goal_turns_on_attach(snapshot.state)}
        )
        adapter._translated_state = snapshot.state
        return SessionEventSubscription(
            snapshot=snapshot, events=self._translated_events(streams)
        )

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
            callback = validate_history_entry(raw)
            if isinstance(callback, PublicCallbackEntry):
                callbacks.append(
                    with_available_path_scopes(with_approval_display(callback))
                )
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
        state = self._states.get(session_id)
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
        state = self._states.get(session_id)
        return state is None or state.answering(api_callback_id, output)

    def answer_refused(
        self, session_id: str, api_callback_id: str, output: JsonValue
    ) -> None:
        """Forget the client's answer ``output`` the runtime did not take."""
        state = self._states.get(session_id)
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
        adapter = self._adapter
        streams = self._streams
        if not adapter._events_subscribed or streams is None:
            return
        _, extensions = await self.commands.transport.read_with_extensions(
            ApiSessionReadParams(session_id=adapter.session_id)
        )
        await streams.wait_observed(adapter.session_id, extensions.last_event_id)

    async def read_window(self, window: int) -> ApiHistoryWindow:
        """The root's latest ``window`` history entries, read with ``history/list``.

        ``window`` counts Session API entries, as a tool's call and result are
        two; each window ends where the latest one does, so the adapter cuts
        a client's page from it as on the direct path, whose cursors are
        public entry IDs.
        """
        adapter = self._adapter
        await self.commands.ensure_open()
        session_id = adapter.session_id
        latest = await self._history_page(
            session_id, ApiPageRequest(limit=window, direction="backward")
        )
        page = await self._with_lone_result_call(session_id, latest)
        has_older = page.next_cursor is not None
        projection = ApiHistoryProjection(session_id, adapter._session_display_roots())
        history = with_app_server_entries(
            projection.reset(page.items),
            has_older=has_older,
            goal_notices=adapter._goal_notices.notices,
            mcp_apps=adapter._mcp_apps,
            plugin_owners=adapter._plugin_owners,
        )
        return ApiHistoryWindow(
            history=history,
            history_before_cursor=history[0].id if history and has_older else None,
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
        """What the root Session bound, read with ``plugin/info``."""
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

        The API compacts and publishes in one step. The stream is held from
        before the request until the reply is out, and the reply's state is
        the compacted one, so clients apply the updates after it.
        """
        adapter = self._adapter
        adapter._hold_events()
        self._events_released.clear()
        streams = self._streams
        # Only a followed stream's state moves with the compaction's updates.
        followed = streams is not None and adapter._events_subscribed
        try:
            before = await self._read(adapter.session_id, 1)
            compacted_reply = await harness_call(
                self.commands.compact(params.extra_instructions or None)
            )
            if streams is not None and followed:
                await self._pretranslate_batches(
                    streams, before[0].last_event_id, compacted_reply.last_event_id
                )
        except BaseException:
            self._pretranslated.clear()
            adapter._release_event_hold()
            self._events_released.set()
            adapter._wake_prompt_queue()
            raise
        state = adapter._translated_state if followed else None
        if state is None:
            read, extensions = await self._read(adapter.session_id, HISTORY_PAGE_WINDOW)
            compacted = ApiSessionState(
                adapter.session_id,
                adapter._session_display_roots(),
                approvals=self._approvals,
                read_projections=self._read_projections,
            )
            await asyncio.to_thread(compacted.reset, read, extensions)
            state = self._read_response(compacted, read).state
        after_response, on_response_abandoned = adapter._release_events_after_reply(
            None, None, on_release=self._events_released.set
        )
        return SessionBackendResult(
            response=SessionCompactResponse(
                summary=compacted_reply.summary or "",
                state=state,
                session_log=await adapter._session_log_summary(),
            ),
            after_response=after_response,
            on_response_abandoned=on_response_abandoned,
        )

    async def reset_after_rewind(self) -> None:
        """Read the root again: no Session API event removes entries.

        The Session and its latest Turn are taken from the same read as the
        history. The rewind reply carries them, so later updates are patches
        against what the client holds.
        """
        adapter = self._adapter
        state = self._states.get(adapter.session_id)
        if state is None:
            return
        read, extensions = await self._read(adapter.session_id, HISTORY_PAGE_WINDOW)
        # This is the followed state, which stream batches change on the loop,
        # so it resets on the loop too.
        state.reset(read, extensions)
        previous = adapter._translated_state
        if previous is not None:
            reread = self._read_response(state, read).state
            adapter._translated_state = previous.model_copy(
                update={
                    "session": reread.session,
                    "history": reread.history,
                    "turns": reread.turns,
                }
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
        state = self._states.get(self._adapter.session_id)
        if state is not None:
            return state.context_usage, state.reading_kept, state.reading_position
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
        state = self._states.get(self._adapter.session_id)
        usage = state.context_usage if state is not None else None
        if state is None or usage is None:
            return None
        return context_size(usage), state.reading_position

    def follower_feed(self) -> SessionApiFeed:
        """The Session follower's own stream of the root Session."""
        adapter = self._adapter
        return SessionApiFeed(
            self.commands,
            display_roots=adapter._session_display_roots,
            public_turn=public_turn,
            approvals=self._approvals,
            read_projections=self._read_projections,
        )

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

    async def close(self) -> None:
        """Stop deciding approvals; open ones wait for the next attach."""
        if self._relist is not None:
            self._relist.cancel()
            self._relist = None
        self._relist_delay = STREAM_RETRY_SECONDS
        self._relist_failures.clear()
        if self._gate is not None:
            await self._gate.close()
            self._gate = None

    async def _start_gate(self) -> None:
        """Start the approval gate once, with the approvals still open."""
        transport = self.commands.approvals
        if transport is None or self._approvals is None:
            return
        adapter = self._adapter
        if self._gate is None:
            self._gate = ApprovalGate(
                root_session_id=adapter.session_id,
                transport=transport,
                rules=ResolverApprovalRules(
                    # The current context's: a move to another folder replaces it.
                    lambda: adapter._context.permissions,
                    # No subagent profile is declared yet, so a subagent's
                    # calls follow the root's rules; nothing provides tools.
                    profile_resolver=lambda _: None,
                    builtin_modes=lambda: cast(
                        Mapping[str, ToolMode], adapter._adapter_config.tool_modes
                    ),
                    provided_modes=lambda: {},
                    provided_default=lambda: adapter._adapter_config.provided_tool_mode,
                    # Only a tool call policy reads them, and none runs.
                    roots=lambda: ((), ()),
                    remembered_approvals=lambda: adapter._remembered_approvals,
                ),
                prompts=self._approvals,
                mode=SessionMode(
                    bypass=lambda: adapter._adapter_config.bypass_approval,
                    smart_approve=lambda: False,
                    can_ask_user=lambda: adapter._scheduled_loops_enabled,
                ),
                record=_log_approval,
                facts=lambda _: ConversationFacts(None, ()),
                timeouts=adapter._approval_timeout_state,
                on_timeout=adapter._record_gate_approval_timed_out,
                opened_at_lookup=self._callback_opened_at,
            )
        try:
            await self._gate.attach()
        except Exception:
            logger.warning(
                "Could not read the open approvals of Session %s",
                adapter.session_id,
                exc_info=True,
            )

    def _gate_open_approvals(
        self, session_id: str, read: ApiSessionReadResponse
    ) -> None:
        """Pass the approvals a subagent's read finds open to the gate: its
        stream, which follows from the read, brings only later ones.
        """
        if self._gate is None:
            return
        for callback in read.state.active_callbacks:
            approval = open_approval(session_id, callback)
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

    def release_events(self) -> None:
        """Let the stream go on, as the adapter shuts down."""
        self._events_released.set()

    def forget_child(self, child_id: str) -> None:
        """Drop a stopped subagent's state: the Harness has unloaded it."""
        self._states.pop(child_id, None)
        self._child_telemetry.pop(child_id, None)

    async def _pretranslate_batches(
        self, streams: SessionApiStreams, after_event_id: str, last_event_id: str
    ) -> None:
        """Translate the root's batches up to ``last_event_id`` before a reply.

        The reply then carries the state those batches lead to, under the
        client event ID they end on. The live stream yields the same events
        later, unchanged, so the client sees each one once.
        """
        if after_event_id == last_event_id:
            return
        session_id = self._adapter.session_id
        reader = self.commands.transport.read_stream(
            EventsReadParams(session_id=session_id, after_event_id=after_event_id)
        )
        try:
            async for batch in reader:
                session_batch = SessionBatch(session_id, batch)
                events = [
                    event async for event in self._batch_events(streams, session_batch)
                ]
                self._pretranslated[batch.events[-1].event_id] = events
                if any(item.event_id == last_event_id for item in batch.events):
                    return
        finally:
            await cast(Any, reader).aclose()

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
        self, session_id: str, history_limit: int
    ) -> tuple[ApiSessionReadResponse, VibeSessionReadResponse]:
        """A read of the latest ``history_limit`` entries, as the direct path counts them.

        The direct path counts a tool's call and result as one entry, the API
        as two (``_filled_page``).
        """
        read, extensions = await self._read_page(session_id, history_limit)
        history = read.state.history
        if history is None:
            return read, extensions
        filled = await self._filled_page(session_id, history, history_limit)
        if filled is history:
            return read, extensions
        state = read.state.model_copy(update={"history": filled})
        return read.model_copy(update={"state": state}), extensions

    async def _filled_page(
        self, session_id: str, history: Page[HistoryEntry], limit: int
    ) -> Page[HistoryEntry]:
        """``history``, widened to the latest ``limit`` tools, messages and
        other entries, counting a tool's result with its call.

        A missing entry is at most two API entries, so one older read usually
        fills the page; what it brings past the limit is cut off. A cut page
        keeps the cursor it was read from only to say older entries exist:
        nothing pages from it. With parallel calls, a kept result whose call
        was cut belongs to an entry past the limit and projects to nothing.
        The page cursor stays valid while entries are appended, so the older
        reads continue the same page however the Session moved on.
        """
        page = history
        while (
            page.next_cursor is not None
            and (missing := limit - _counted_entries(page.items)) > 0
        ):
            older = await self._history_page(
                session_id,
                ApiPageRequest(
                    limit=2 * missing, direction="backward", cursor=page.next_cursor
                ),
            )
            items = _latest_entries([*page.items, *older.items], limit)
            cut = len(items) < len(page.items) + len(older.items)
            page = page.model_copy(
                update={
                    "items": items,
                    "next_cursor": page.next_cursor if cut else older.next_cursor,
                }
            )
        return page

    async def _with_lone_result_call(
        self, session_id: str, history: Page[HistoryEntry]
    ) -> Page[HistoryEntry]:
        """``history``, with the call of a result at its older edge added.

        A page that ends at a result keeps it only with its call, so the entry
        just before the page edge joins it. The page cursor stays valid while
        entries are appended, so that entry is the call however the Session
        moved on.
        """
        if not _starts_with_a_lone_result(history):
            return history
        older = await self._history_page(
            session_id,
            ApiPageRequest(limit=1, direction="backward", cursor=history.next_cursor),
        )
        return history.model_copy(
            update={
                "items": [*history.items, *older.items],
                "next_cursor": older.next_cursor,
            }
        )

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
        return await self.commands.transport.read_with_extensions(
            ApiSessionReadParams(
                session_id=session_id,
                history=ApiPageRequest(limit=history_limit, direction="backward"),
                turns=ApiPageRequest(limit=1, direction="backward"),
            )
        )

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
        response = self._adapter._root_read_response(
            HarnessSessionSnapshot(
                state=state.runtime_state(), history_limit=0, watermark=0
            ),
            event_id=event_id,
            projected_history=(
                ProjectedHistory(
                    entries=self._linked_history(state, live_from),
                    has_older=has_older,
                    apps_linked=True,
                )
                if live_from is not None
                else ProjectedHistory(entries=state.history, has_older=has_older)
            ),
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
        start = unchanged if source is projection else 0
        adapter = self._adapter
        changed = adapter._plugin_owners.apply(adapter._mcp_apps.apply(history[start:]))
        linked = [*linked[:start], *changed]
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
        return list(linked)

    async def _adopt_child(
        self,
        child_id: str,
        read: ApiSessionReadResponse,
        extensions: VibeSessionReadResponse,
    ) -> None:
        adapter = self._adapter
        state = ApiSessionState(
            child_id,
            adapter._session_display_roots(),
            approvals=self._approvals,
            root=False,
        )
        await asyncio.to_thread(state.reset, read, extensions)
        self._states[child_id] = state
        adapter._child_states[child_id] = self._child_public_state(state)
        from vibe.app_server._unified_harness_backend_adapter import (
            _entry_effect_id,
            _ShellTelemetry,
            _terminal_compaction_effect,
            _terminal_tool_effect,
        )

        telemetry = self._child_telemetry.setdefault(
            child_id, _ChildTelemetry(_ShellTelemetry())
        )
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
                    telemetry.recorded.add(effect_id)
                    telemetry.shell.quality(
                        entry, adapter._context.permissions.command_environment
                    )

    def _child_public_state(self, state: ApiSessionState) -> PublicSessionState:
        return self._adapter._child_read_state(
            state.session_id,
            HarnessSessionSnapshot(
                state=state.runtime_state(), history_limit=0, watermark=0
            ),
            projected_history=ProjectedHistory(entries=state.history, has_older=False),
        )

    async def _translated_events(
        self, streams: SessionApiStreams
    ) -> AsyncIterator[SessionBackendEvent]:
        """The client's events, from the Session API streams.

        Each batch holds every item of one Runtime update and is applied to
        that Session's state as a whole before its events are published.
        """
        adapter = self._adapter
        try:
            await adapter._mark_events_subscribed()
            async for item in adapter._with_host_events(
                _batches_as_events(streams, self._events_released)
            ):
                if isinstance(item, SessionBackendEvent):
                    yield item
                    await adapter._settle_host_event()
                    continue
                session_batch = cast(SessionBatch, item["batch"])
                self._acknowledge_dropped(streams, session_batch)
                pretranslated = self._pretranslated.pop(
                    session_batch.batch.events[-1].event_id, None
                )
                if pretranslated is not None:
                    for backend_event in pretranslated:
                        yield backend_event
                else:
                    async for backend_event in self._batch_events(
                        streams, session_batch
                    ):
                        yield backend_event
                event_ids = [event.event_id for event in session_batch.batch.events]
                streams.observed(session_batch.session_id, event_ids)
                if session_batch.session_id == adapter.session_id:
                    self._resolve_reads(event_ids)
        finally:
            await streams.close()
            self._resolve_reads(list(self._pending_reads))
            await adapter._finish_event_stream()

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
            self._resolve_reads(dropped)

    def _resolve_reads(self, event_ids: Sequence[str]) -> None:
        for event_id in event_ids:
            for waiter in self._pending_reads.pop(event_id, ()):
                if not waiter.done():
                    waiter.set_result(self._adapter._event_id)

    async def _read_cursor(self, event_id: str) -> int:
        """The client event ID that covers the API event ``event_id``.

        It is taken when the stream publishes that event, not later, so a read
        never claims updates it does not include. An event already published
        takes the current ID, as the Runtime path does.
        """
        adapter = self._adapter
        streams = self._streams
        if (
            not adapter._events_subscribed
            or streams is None
            or streams.is_observed(adapter.session_id, event_id)
        ):
            return adapter._event_id
        waiter: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        self._pending_reads.setdefault(event_id, []).append(waiter)
        return await waiter

    async def _batch_events(
        self, streams: SessionApiStreams, session_batch: SessionBatch
    ) -> AsyncIterator[SessionBackendEvent]:
        adapter = self._adapter
        state = self._states.get(session_batch.session_id)
        if state is None:
            return
        # A move changes the folder paths are shown from: entries shown before
        # it are shown again from the new one, as a read shows them.
        state.history_projection.set_display_roots(adapter._session_display_roots())
        applied = state.apply(session_batch.batch)
        self._gate_batch(session_batch)
        root = session_batch.session_id == adapter.session_id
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
            previous = adapter._translated_state
            if previous is None:
                raise RuntimeError("Unified event stream has no translated state")
            if root:
                translated, current = await self._root_update(state, applied, previous)
                # Only a question's resolution joins the client's history.
                self._question_resolved |= any(
                    cast(Mapping[str, Any], callback["detail"]).get("kind")
                    == "user_input"
                    for callback in applied.resolved_callbacks
                )
            else:
                self._record_child_telemetry(
                    state,
                    [
                        change.raw
                        for change in applied.history_changes
                        if change.raw is not None
                    ],
                )
                translated, current = await self._child_update(state, previous)
            adapter._translated_state = current
            if root and applied.turn_terminated:
                adapter._settle_configuration_at_turn_end()
            async for backend_event in adapter._with_turn_start_effects(translated):
                yield backend_event
        for kind, callbacks in (
            ("callback_requested", applied.opened_callbacks),
            ("callback_resolved", applied.resolved_callbacks),
        ):
            for callback in callbacks:
                for backend_event in (
                    adapter._callback_events({"type": kind, "callback": callback}) or []
                ):
                    yield backend_event
        for backend_event in await self._closing_events(
            streams, session_batch, applied.signals
        ):
            yield backend_event

    async def _root_update(
        self,
        state: ApiSessionState,
        applied: AppliedBatch,
        previous: PublicSessionState,
    ) -> tuple[list[SessionBackendEvent], PublicSessionState]:
        adapter = self._adapter
        runtime = state.runtime_state()
        changed = runtime.model_copy(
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
        adapter._record_root_update(changed)
        with adapter._translating_goal_update():
            await adapter._drain_pending_shell_effects()
            # A live update keeps the window it extends, older entries included.
            current = self._read_response(
                state,
                has_older=previous.history_before_cursor is not None,
                live_from=previous,
            ).state
            adapter._track_context_tokens(current)
            current = current.model_copy(
                update={"history_before_cursor": previous.history_before_cursor}
            )
            adapter._rewind_snapshots.observe(current)
            current = await adapter._record_unseen_transition(previous, current)
            current = await adapter._observe_goal_turns(previous, current)
        current = _with_settled_callbacks_kept(previous, current)
        return adapter._translate_snapshot_update(previous, current)

    def _record_child_telemetry(
        self,
        state: ApiSessionState,
        entries: Sequence[JsonObject],
        execution_metadata: Mapping[str, tuple[str | None, int | None, int | None]]
        | None = None,
    ) -> None:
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
            _terminal_tool_effect,
        )

        telemetry = self._child_telemetry.get(state.session_id)
        if telemetry is None:
            return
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
                tools.append((
                    metadata[0] if metadata is not None else None,
                    telemetry.message_id(entry),
                    tool,
                    telemetry.shell.quality(
                        entry, self._adapter._context.permissions.command_environment
                    ),
                ))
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
                    **tool.properties(),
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
        self, state: ApiSessionState, root_state: PublicSessionState
    ) -> tuple[list[SessionBackendEvent], PublicSessionState]:
        adapter = self._adapter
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
                events.extend(await self._subagent_registered(streams, child_id))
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
        if self._relist is not None:
            return
        delay = self._relist_delay
        self._relist_delay = min(delay * 2, RELIST_SECONDS)
        root_id = self._adapter.session_id

        def relist() -> None:
            self._relist = None
            streams = self._streams
            if streams is None:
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

    async def _subagent_registered(
        self, streams: SessionApiStreams, child_id: str
    ) -> list[SessionBackendEvent]:
        """Follow a subagent the root just started.

        Its stream starts after the read, so the callbacks the read finds open
        are sent from the read.
        """
        adapter = self._adapter

        async def adopt(child_read: SessionRead) -> None:
            try:
                await adapter._event_id_ceilings.load(child_id)
                await self._adopt_child(child_id, *child_read)
            except BaseException:
                # Not followed: a later call reads and adopts it again.
                self.forget_child(child_id)
                raise
            self._gate_open_approvals(child_id, child_read[0])

        child_read = await streams.add_child(child_id, adopt)
        if child_read is None:
            return []
        # Read after the adoption: other writers can change it while the
        # child's read projects in a thread.
        previous = adapter._translated_state
        if previous is None:
            return []
        streams.mark_baseline(child_id, child_read[0].last_event_id)
        current = adapter._state_with_child_summaries(previous)
        translated, current = adapter._child_summary_events(previous, current)
        adapter._translated_state = current
        for callback in self._states[child_id].open_callback_entries():
            translated.extend(
                adapter._callback_events({
                    "type": "callback_requested",
                    "callback": callback,
                })
                or []
            )
        return translated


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
        and payload.entry.name == _SPAWN_TOOL
        and payload.entry.error is None
        for item in batch.events
    )


async def _log_approval(line: ApprovalLine) -> None:
    logger.debug("Approval decided: %s", line)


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


def _starts_with_a_lone_result(history: Page[HistoryEntry]) -> bool:
    """Whether the page's oldest entry is a tool result read without its call."""
    if not history.items or history.next_cursor is None:
        return False
    oldest = min(history.items, key=lambda entry: entry.index)
    return isinstance(oldest, ToolResultHistoryEntry)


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


async def _batches_as_events(
    streams: SessionApiStreams, released: asyncio.Event
) -> AsyncIterator[dict[str, Any]]:
    """The streams' batches, wrapped so the host-event merge can carry them.

    A batch waits for ``released`` here, ahead of the merge: while compaction
    holds its updates, the Host's own events still go out, and a request
    waiting for them does not wait for the reply that releases the batch.
    """
    async for session_batch in streams:
        await released.wait()
        yield {"batch": session_batch}


__all__ = ["SessionApiPath"]
