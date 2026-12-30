"""Project the Unified Harness's session data into what Vibe's clients see.

A read, a listing or an event from the runtime arrives in the Harness's own
models; the functions here turn it into Vibe's public session, history, turns
and event envelopes. They hold no adapter: the adapter and the Session API path
both call them, so the projection lives here, outside both.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from http import HTTPStatus
import json
import os
from pathlib import Path
import sys
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol, cast, get_args

from pydantic import TypeAdapter

from mistralai_vibe_local_harness.session_protocol import (
    PublicSession as HarnessPublicSession,
    PublicSessionState as HarnessPublicSessionState,
    SessionReadParams as HarnessSessionReadParams,
    SessionSnapshot as HarnessSessionSnapshot,
    TokenUsage as HarnessTokenUsage,
)
from mistralai_vibe_local_harness.vibe._history import history_entry_id, history_window
from vibe.app_server._error_message_cap import bounded_error_message
from vibe.app_server._goal_notice_store import with_goal_notices
from vibe.app_server._harness_errors import raise_unsupported
from vibe.app_server._local_projects import LocalProject
from vibe.app_server._loop_prompt import project_loop_preview, project_loop_queue
from vibe.app_server._mcp_apps import SessionMcpApps, recorded_mcp_apps
from vibe.app_server._model import ProtocolModel, validate_backend_wire
from vibe.app_server._plugin_mention import (
    is_plugin_hint_context_entry,
    plugin_hint_indices,
    public_user_preview,
)
from vibe.app_server._plugin_owners import SessionPluginOwners, recorded_owners
from vibe.app_server._projector import EventProjector, ProjectedUpdate
from vibe.app_server._session_backend_port import (
    SessionBackendError,
    SessionBackendEvent,
)
from vibe.app_server._session_capabilities import (
    SessionRuntimeType,
    session_capabilities,
)
from vibe.app_server._session_data_store import SessionDataStore
from vibe.app_server._session_lease_poll import LeaseHolder
from vibe.app_server._session_message import (
    is_session_message,
    project_session_message_preview,
    public_session_message_content,
)
from vibe.app_server._session_seen_state import SessionSeenState
from vibe.app_server._skill_invocation import (
    invoked_skill_payloads,
    is_invoked_skill_context_entry,
    selected_skill_display_names,
    skill_invocation_display_names,
    without_skill_invocation_display,
)
from vibe.app_server._state import history_page
from vibe.app_server._time import now_ms
from vibe.app_server._tool_approvals import (
    RecordedApproval,
    apply_tool_approvals,
    recorded_approvals,
)
from vibe.app_server._unified_history_projection import (
    project_callback_entry,
    project_raw_history_entry,
)
from vibe.app_server._unified_scheduled_loops import ScheduledPrompt
from vibe.app_server._utils import _REFUSED_CREDENTIAL_STATUSES, optional_time_ms
from vibe.app_server.events import (
    ArtifactCreated,
    ArtifactDismissed,
    ArtifactUpdated,
    HistoryEntryAdded,
    HistoryEntryUpdated,
    SessionSnapshot,
    SessionUpdated,
    StatsUpdated,
    TurnCompleted,
    TurnQueueUpdated,
    TurnRetrying,
    TurnStarted,
    TurnSteered,
)
from vibe.app_server.models import (
    AgentSummary,
    ApprovalPolicySummary,
    ArchivedSessionStatus as VibeArchivedSessionStatus,
    BlockedSessionStatus as VibeBlockedSessionStatus,
    BudgetStopReason,
    EffectDetail,
    EffectState,
    FailedSessionStatus as VibeFailedSessionStatus,
    GenericEffectDetail,
    IdleSessionStatus as VibeIdleSessionStatus,
    PublicBackgroundProcess,
    PublicCallbackEntry,
    PublicEffectEntry,
    PublicError,
    PublicGoal,
    PublicHistoryEntry,
    PublicNoticeEntry,
    PublicRetryCategory,
    PublicRetryState,
    PublicSession,
    PublicSessionProject,
    PublicSessionState,
    PublicSessionStatus as VibePublicSessionStatus,
    PublicSessionWorktree,
    PublicTurn,
    PublicTurnQueue,
    PublicTurnStatus,
    ReadOnlyReason,
    RunningSessionStatus as VibeRunningSessionStatus,
    ScheduledLoop,
    SkillEffectDetail,
    TokenUsage as VibeTokenUsage,
    TurnErrorCode,
)
from vibe.app_server.protocol import (
    SESSION_LIST_CURSOR_INVALID,
    SESSION_LIST_CURSOR_MISMATCH,
    ArtifactCreatedParams,
    ArtifactDismissedParams,
    ArtifactUpdatedParams,
    HistoryEntryAddedParams,
    HistoryEntryUpdatedParams,
    LocalProjectCloudOwner,
    ProtocolErrorCode,
    SessionHistoryListParams,
    SessionHistoryListResponse,
    SessionLeaseHolder,
    SessionListCursorRefusal,
    SessionListOrder,
    SessionListParams,
    SessionReadParams,
    SessionReadResponse,
    SessionSnapshotParams,
    SessionTextContentBlock,
    SessionTurnsListParams,
    SessionTurnsListResponse,
    SessionUpdatedParams,
    TurnCompletedParams,
    TurnContextInputEntry,
    TurnQueueUpdatedParams,
    TurnRetryingParams,
    TurnStartedParams,
    TurnSteeredParams,
    TurnUserInputEntry,
)
from vibe.core.types import SessionMetadata, SessionProject

if TYPE_CHECKING:
    from vibe.app_server._host_effect_rows import HostRow
    from vibe.core.plugins import ResolvedPluginSnapshot

HISTORY_PAGE_WINDOW = 500
# How many sessions' history windows ``HistoryWindows`` remembers.
_HISTORY_WINDOW_SESSIONS = 64


def metadata_bumped_at_ms(metadata: SessionMetadata | None) -> int | None:
    return optional_time_ms(metadata.bumped_at) if metadata is not None else None


def metadata_pinned_at_ms(metadata: SessionMetadata | None) -> int | None:
    return optional_time_ms(metadata.pinned_at) if metadata is not None else None


def metadata_archived_at_ms(metadata: SessionMetadata | None) -> int | None:
    return optional_time_ms(metadata.archived_at) if metadata is not None else None


# Harness completion-failure codes, in the vocabulary clients are given. A code
# left unmapped reaches them as a string no `TurnErrorCode` branch matches, so
# the turn is treated as an unknown failure.
_HARNESS_ERROR_CODES: Final[dict[str, TurnErrorCode]] = {
    "context_overflow": TurnErrorCode.CONTEXT_TOO_LONG,
    "images_not_supported": TurnErrorCode.IMAGES_NOT_SUPPORTED,
    "modality_not_supported": TurnErrorCode.IMAGES_NOT_SUPPORTED,
    "model_stream_failed": TurnErrorCode.BACKEND_ERROR,
    "model_refused": TurnErrorCode.REFUSAL,
    "model_stream_incomplete": TurnErrorCode.INCOMPLETE_STREAM,
    "model_unauthorized": TurnErrorCode.INVALID_API_KEY,
    "model_credential_unavailable": TurnErrorCode.CREDENTIAL_UNAVAILABLE,
    "pricing_unavailable": TurnErrorCode.PRICING_UNAVAILABLE,
    # Target runtime codes. ``completion_rejected`` is a 4xx the runtime
    # treats as permanent; it is a backend error here on purpose, as on the
    # local runtime, which offers a retry after any failed request but a
    # refused credential. The error's ``details`` keep the HTTP status.
    # ``completion_failed_permanently`` stays unmapped so no retry is offered.
    "completion_rejected": TurnErrorCode.BACKEND_ERROR,
    "completion_unavailable": TurnErrorCode.BACKEND_ERROR,
    "completion_failed": TurnErrorCode.BACKEND_ERROR,
    "completion_timed_out": TurnErrorCode.BACKEND_ERROR,
    "completion_rate_limited": TurnErrorCode.RATE_LIMIT,
    "completion_unauthorized": TurnErrorCode.INVALID_API_KEY,
    "completion_billing_denied": TurnErrorCode.USAGE_LIMIT,
    "completion_context_too_large": TurnErrorCode.CONTEXT_TOO_LONG,
}


# A failed model stream is refined by the HTTP status it failed with.
_STREAM_FAILURE_CODES: Final[dict[int, TurnErrorCode]] = {
    HTTPStatus.TOO_MANY_REQUESTS: TurnErrorCode.RATE_LIMIT,
    HTTPStatus.PAYMENT_REQUIRED: TurnErrorCode.USAGE_LIMIT,
    **dict.fromkeys(_REFUSED_CREDENTIAL_STATUSES, TurnErrorCode.INVALID_API_KEY),
}


@dataclass(frozen=True, slots=True)
class SessionPins:
    """What a session runs, in the ``PublicSession`` fields that already say so.

    Picking the default back writes an empty pin rather than clearing it, so
    every value here is normalised to ``None`` for "follows the default".
    """

    model: str | None = None
    reasoning_effort: str | None = None
    agent: AgentSummary | None = None
    approval_policy: ApprovalPolicySummary | None = None


_NO_SESSION_PINS = SessionPins()


def harness_probe_read_params(params: SessionReadParams) -> HarnessSessionReadParams:
    return HarnessSessionReadParams(
        session_id=params.session_id, history_limit=params.history_limit + 1
    )


def _window_and_older(
    entries: Sequence[dict[str, Any]], history_limit: int
) -> tuple[list[dict[str, Any]], str | None, bool]:
    """The shown window, the id of the entry just above it, and whether any
    entry is above it; a lazily loaded history reads no older chunk.
    """
    window = history_window(entries, history_limit)
    older = len(entries) - len(window)
    return window, history_entry_id(entries, older - 1) if older else None, older > 0


def without_probe(
    snapshot: HarnessSessionSnapshot, history_limit: int
) -> HarnessSessionSnapshot:
    """Drop the extra probed entry, recording it as the page's `cursor.before`.

    The Harness trims a read to its limit without setting `cursor.before`, so
    reading one entry more is the only sign that older history exists.
    """
    history = snapshot.state.history
    if len(history.entries) <= history_limit:
        return snapshot
    kept, before, _older = _window_and_older(history.entries, history_limit)
    page = history.model_copy(
        update={
            "entries": kept,
            "cursor": history.cursor.model_copy(update={"before": before}),
        }
    )
    return snapshot.model_copy(
        update={
            "state": snapshot.state.model_copy(update={"history": page}),
            "history_limit": history_limit,
        }
    )


class _HistoryWindow(Protocol):
    """A latest window of public history, and where older history resumes."""

    @property
    def history(self) -> list[PublicHistoryEntry] | None: ...

    @property
    def history_before_cursor(self) -> str | None: ...


async def read_widening_window[WindowT: _HistoryWindow](
    read: Callable[[int], Awaitable[WindowT]],
    *,
    start_window: int = HISTORY_PAGE_WINDOW,
    enough: Callable[[list[PublicHistoryEntry]], bool] | None = None,
) -> tuple[WindowT, list[PublicHistoryEntry], int, bool]:
    """Read latest windows, doubling the limit until one fits or history runs out.

    Reads probe one entry past the window, so a missing `history_before_cursor`
    is exact; a read that ignores its limit stops growing instead of looping.
    """
    window = start_window
    loaded = -1
    while True:
        state = await read(window)
        history = state.history or []
        complete = state.history_before_cursor is None or len(history) == loaded
        if complete or (enough is not None and enough(history)):
            return state, history, window, complete
        loaded = len(history)
        window *= 2


class HistoryWindows:
    """Page history out of Harness reads that each return a latest window.

    The Harness cannot read before a cursor, so a page needs a window reaching
    past it. Each session keeps the window its last page needed, so scrolling
    back reads about one window per page instead of doubling up from the tail.
    """

    def __init__(self) -> None:
        self._sizes: dict[str, int] = {}

    async def list(
        self,
        params: SessionHistoryListParams,
        read: Callable[[int], Awaitable[_HistoryWindow]],
    ) -> SessionHistoryListResponse:
        backward = params.sort_direction == "backward"
        before = params.cursor if backward else None
        history, window, complete = await self._read(
            params.session_id, read, before, params.limit
        )
        page = history_page(
            history,
            turn_id=params.turn_id,
            before=before,
            after=None if backward else params.cursor,
            limit=params.limit,
        )
        next_cursor = page.cursor.before if backward else page.cursor.after
        # A window that starts mid-history still has older entries before it.
        if (
            backward
            and not complete
            and page.entries
            and page.entries[0].id == history[0].id
        ):
            next_cursor = page.entries[0].id
        # A complete window still serves the older pages; only the last one forgets it.
        if next_cursor is None:
            self._sizes.pop(params.session_id, None)
        else:
            self._remember(params.session_id, window)
        return SessionHistoryListResponse(
            items=page.entries,
            next_cursor=next_cursor,
            previous_cursor=page.cursor.after if backward else page.cursor.before,
        )

    async def _read(
        self,
        session_id: str,
        read: Callable[[int], Awaitable[_HistoryWindow]],
        before: str | None,
        limit: int,
    ) -> tuple[list[PublicHistoryEntry], int, bool]:
        def window_reaches(history: list[PublicHistoryEntry]) -> bool:
            end = (
                len(history)
                if before is None
                else next(
                    (
                        index
                        for index, entry in enumerate(history)
                        if entry.id == before
                    ),
                    None,
                )
            )
            return end is not None and end >= limit

        _, history, window, complete = await read_widening_window(
            read,
            start_window=self._sizes.get(session_id, HISTORY_PAGE_WINDOW),
            enough=window_reaches,
        )
        return history, window, complete

    def _remember(self, session_id: str, window: int) -> None:
        """Keep the most recently paged sessions' windows, evicting the oldest."""
        self._sizes.pop(session_id, None)
        self._sizes[session_id] = window
        if len(self._sizes) > _HISTORY_WINDOW_SESSIONS:
            del self._sizes[next(iter(self._sizes))]


@dataclass(frozen=True, slots=True)
class _ProjectedEntry:
    source: Mapping[str, Any]
    history: list[PublicHistoryEntry]


# Projection is pure and public entries are never mutated, so states share them.
class HistoryProjections:
    def __init__(self) -> None:
        self._by_id: dict[str, _ProjectedEntry] = {}
        self._display_roots: tuple[Path, ...] = ()

    def project(
        self,
        window: Sequence[Mapping[str, Any]],
        display_roots: tuple[Path, ...],
        *,
        session_id: str,
    ) -> list[PublicHistoryEntry]:
        previous, self._by_id = self._by_id, {}
        # Displayed paths depend on the roots, so a moved workspace reprojects.
        if display_roots != self._display_roots:
            previous, self._display_roots = {}, display_roots
        history: list[PublicHistoryEntry] = []
        for raw_entry in window:
            entry_id = raw_entry.get("id")
            if not isinstance(entry_id, str):
                history.extend(
                    project_raw_history_entry(
                        raw_entry, display_roots, session_id=session_id
                    )
                )
                continue
            projected = previous.get(entry_id)
            if projected is None or projected.source is not raw_entry:
                public_entries = (
                    projected.history
                    if projected is not None and projected.source == raw_entry
                    else project_raw_history_entry(
                        raw_entry, display_roots, session_id=session_id
                    )
                )
                # The Harness rebuilds an entry once when it persists it, then
                # repeats that object: keep the newer one to match it by identity.
                projected = _ProjectedEntry(raw_entry, public_entries)
            self._by_id[entry_id] = projected
            history.extend(projected.history)
        return history


def lease_holder(holder: LeaseHolder | None) -> SessionLeaseHolder | None:
    return None if holder is None else SessionLeaseHolder(process_id=holder.process_id)


@dataclass(frozen=True, slots=True)
class ProjectedHistory:
    """Public history already projected, and whether older entries exist."""

    entries: list[PublicHistoryEntry]
    has_older: bool
    apps_linked: bool = False
    """Whether ``entries`` already link their MCP app routes and plugin owners."""
    older_cursor: str | None = None
    """The cursor that reads the history before ``entries``, when the entries'
    source has one: a Session that is open. A state read from a closed Session
    names the first entry's ID instead, which that route reads as a cursor."""


def project_older_page(
    snapshot: HarnessSessionSnapshot, cwd: str | None, params: SessionHistoryListParams
) -> ProjectedHistory | None:
    """Project a page around an entry-ID cursor, or leave the full window to the caller."""
    cursor = params.cursor
    if (
        params.sort_direction != "backward"
        or params.turn_id is not None
        or cursor is None
    ):
        return None
    entries = snapshot.state.history.entries
    end = next(
        (i for i, entry in enumerate(entries) if entry.get("id") == cursor), None
    )
    if end is None or end <= params.limit:
        return None

    # Keep the cursor itself and one visible entry before the page, so both
    # directions have the same anchors as in the full projection. Raw entries
    # may disappear or expand; only take the shortcut when the public page fits.
    roots = display_roots_for(cwd, ())
    history = [
        entry
        for raw in entries[end - params.limit - 1 : end + 1]
        for entry in project_raw_history_entry(raw, roots, session_id=params.session_id)
    ]
    if not any(entry.id == cursor for entry in history[params.limit + 1 :]):
        return None
    return ProjectedHistory(entries=history, has_older=True)


def read_response(  # noqa: PLR0913 - one read input per keyword, all keyword-only
    snapshot: HarnessSessionSnapshot,
    cwd: str | None,
    *,
    event_id: int | None = None,
    metadata: SessionMetadata | None = None,
    runtime_type: SessionRuntimeType,
    pins: SessionPins = _NO_SESSION_PINS,
    worktree: PublicSessionWorktree | None = None,
    projections: HistoryProjections | None = None,
    workspace_roots: Sequence[Path] = (),
    # Required on purpose: a caller that forgets the session's loops or starter
    # must fail loudly instead of silently publishing a state without them.
    scheduled_loops: Sequence[ScheduledPrompt],
    # Required for the same reason: None means the session has no goal.
    goal: PublicGoal | None,
    # The goal's transcript notices, which the app server keeps (empty for none).
    goal_notices: Sequence[PublicNoticeEntry],
    # Required for the same reason: None means the session runs no connector
    # routes here (a subagent, or a session that is not open).
    mcp_apps: SessionMcpApps | None,
    # Required for the same reason: None means the session names no plugin
    # owners here (a subagent, or a session that is not open).
    plugin_owners: SessionPluginOwners | None,
    started_by_session_id: str | None,
    projected_history: ProjectedHistory | None = None,
    read_only_reason: ReadOnlyReason | None = None,
    # The rows the app server keeps for a target Session (``HostEffectRows``).
    host_effects: Sequence[HostRow] = (),
    tool_approvals: Mapping[tuple[str, str], RecordedApproval] | None = None,
) -> SessionReadResponse:
    display_roots = display_roots_for(cwd, workspace_roots)
    if projected_history is not None:
        # Already projected from Session API entries, one entry at a time.
        history = projected_history.entries
        has_older = projected_history.has_older
        older_cursor = projected_history.older_cursor
        if projected_history.apps_linked:
            mcp_apps = None
            plugin_owners = None
            tool_approvals = None
    else:
        older_cursor = None
        entries = snapshot.state.history.entries
        history_limit = getattr(snapshot, "history_limit", len(entries))
        window, _before, older = _window_and_older(entries, history_limit)
        has_older = older or snapshot.state.history.cursor.before is not None
        history = (
            [
                entry
                for raw_entry in window
                for entry in project_raw_history_entry(
                    raw_entry, display_roots, session_id=snapshot.state.session.id
                )
            ]
            if projections is None
            else projections.project(
                window, display_roots, session_id=snapshot.state.session.id
            )
        )
    history = with_app_server_entries(
        history,
        has_older=has_older,
        goal_notices=goal_notices,
        mcp_apps=mcp_apps,
        plugin_owners=plugin_owners,
        host_effects=host_effects,
        tool_approvals=tool_approvals,
    )
    last_event_id = snapshot.watermark if event_id is None else event_id
    harness_retrying = getattr(snapshot.state, "retrying", None)
    state = PublicSessionState(
        event_id=last_event_id,
        session=public_session(
            snapshot.state.session,
            cwd,
            metadata=metadata,
            pins=pins,
            worktree=worktree,
            scheduled_loops=scheduled_loops,
            goal=goal,
            started_by_session_id=started_by_session_id,
            read_only_reason=read_only_reason,
        ).model_copy(update={"capabilities": session_capabilities(runtime_type)}),
        history_before_cursor=(
            (older_cursor or (history[0].id if history else None))
            if has_older
            else None
        ),
        turns=(
            [public_turn(snapshot.state.latest_turn)]
            if snapshot.state.latest_turn is not None
            else []
        ),
        active_callbacks=_public_active_callbacks(
            snapshot.state.active_callbacks, display_roots
        ),
        turn_queue=public_turn_queue(snapshot.state.turn_queue),
        background_processes=[
            validate_backend_wire(
                PublicBackgroundProcess, process.model_dump(mode="json", by_alias=True)
            )
            # A harness version predating public process summaries exposes no
            # background_processes attribute on its session-state model.
            for process in getattr(snapshot.state, "background_processes", [])
        ],
        retrying=(
            PublicRetryState(
                turn_id=harness_retrying.turn_id,
                category=PublicRetryCategory(harness_retrying.category),
                detail=harness_retrying.detail,
                retry_at=harness_retrying.retry_at,
                retry_attempt=harness_retrying.retry_attempt,
            )
            if harness_retrying is not None
            else None
        ),
    )
    # The entries are validated models already: validating them again would
    # cost each update the length of the history.
    state = state.model_copy(update={"history": history})
    return SessionReadResponse(state=state, last_event_id=last_event_id)


def with_app_server_entries(
    history: list[PublicHistoryEntry],
    *,
    has_older: bool,
    goal_notices: Sequence[PublicNoticeEntry],
    mcp_apps: SessionMcpApps | None,
    plugin_owners: SessionPluginOwners | None,
    host_effects: Sequence[HostRow] = (),
    tool_approvals: Mapping[tuple[str, str], RecordedApproval] | None = None,
    before_at: int | None = None,
) -> list[PublicHistoryEntry]:
    """A window of the Runtime's history with what the app server adds to it.

    The app server keeps goal notices itself, and a target Session's host
    effect rows, which the local runtime keeps in its history; it links MCP app
    routes to their tool effects, names the plugin of each plugin tool call
    and skill load, and attaches recorded tool approvals; ``has_older`` says
    whether older history exists.
    """
    # Host effects first: a goal notice that heads a turn's output goes before
    # the worktree row there, as the local runtime records them.
    history = with_goal_notices(
        history,
        [*host_effects, *goal_notices],
        complete=not has_older,
        before_at=before_at,
    )
    if mcp_apps is not None:
        history = mcp_apps.apply(history)
    if plugin_owners is not None:
        history = plugin_owners.apply(history)
    if tool_approvals:
        history = apply_tool_approvals(history, tool_approvals)
    return history


class StoredToolCalls:
    """What a session's tool-call records add to its history, read without
    opening it: the plugin, the MCP App, and the approval of each call.

    It saw no call made, so every call takes only what it recorded, and
    nothing is written. The records are read once, and only for a window with
    a tool call or skill load: most windows of a long session have none.
    """

    def __init__(
        self, session_dir: Path, session_id: str, *, include_approvals: bool = False
    ) -> None:
        self._session_dir = session_dir
        self._session_id = session_id
        self._include_approvals = include_approvals
        self._recorded: (
            tuple[
                SessionMcpApps,
                SessionPluginOwners,
                dict[tuple[str, str], RecordedApproval],
            ]
            | None
        ) = None

    async def apply(self, state: PublicSessionState) -> PublicSessionState:
        history = state.history or []
        if not any(
            _is_tool_call(entry, include_approvals=self._include_approvals)
            for entry in history
        ):
            return state
        if self._recorded is None:
            records = await asyncio.to_thread(
                SessionDataStore(self._session_dir).read_tool_calls,
                session_id=self._session_id,
            )
            apps = SessionMcpApps()
            apps.restore(recorded_mcp_apps(records))
            owners = SessionPluginOwners(_no_plugins, opened_at=sys.maxsize)
            owners.restore(recorded_owners(records))
            self._recorded = (apps, owners, recorded_approvals(records))
        apps, owners, approvals = self._recorded
        return state.model_copy(
            update={
                "history": apply_tool_approvals(
                    owners.apply(apps.apply(history)), approvals
                )
            }
        )


def _no_plugins() -> ResolvedPluginSnapshot:
    from vibe.core.plugins import ResolvedPluginSnapshot

    return ResolvedPluginSnapshot()


def _is_tool_call(
    entry: PublicHistoryEntry, *, include_approvals: bool = False
) -> bool:
    if not isinstance(entry, PublicEffectEntry):
        return False
    if include_approvals:
        return True
    return isinstance(entry.detail, GenericEffectDetail | SkillEffectDetail)


def is_legacy_stop(entry: PublicHistoryEntry) -> bool:
    """Whether ``entry`` is a deprecated ``subagent.stop`` effect.

    It names its child by agent name, matched against the spawns before it.
    """
    return (
        isinstance(entry, PublicEffectEntry)
        and isinstance(entry.detail, GenericEffectDetail)
        and entry.detail.tool_name == "subagent.stop"
    )


def with_callbacks_in_history(state: PublicSessionState) -> PublicSessionState:
    """``state`` with its open callbacks as history entries, as a resync needs."""
    if not state.active_callbacks:
        return state
    history = {entry.id: entry for entry in state.history or []}
    for callback in state.active_callbacks:
        history[callback.id] = callback
    return state.model_copy(update={"history": list(history.values())})


def display_roots_for(
    cwd: str | None, workspace_roots: Sequence[Path]
) -> tuple[Path, ...]:
    """Where displayed file paths are made relative: the cwd first, then the roots."""
    roots = [Path(os.path.normpath(cwd))] if cwd else []
    return tuple(dict.fromkeys([*roots, *workspace_roots]))


def _public_active_callbacks(
    raw_callbacks: Sequence[object], display_roots: Sequence[Path]
) -> list[PublicCallbackEntry]:
    return [
        callback
        for raw_callback in raw_callbacks
        if (callback := project_callback_entry(raw_callback, display_roots)) is not None
    ]


def harness_event_watermark(event: dict[str, Any]) -> int:
    event_id = event.get("eventId")
    if isinstance(event_id, int):
        return event_id
    if isinstance(event_id, str) and event_id.isdecimal():
        return int(event_id)
    raise_unsupported("a Harness session event without an event id")


def published_harness_state(raw_state: dict[str, Any]) -> HarnessPublicSessionState:
    # Window entries are validated when projected; validating the whole history
    # on every update would cost the session's length.
    raw_history = raw_state.get("history")
    entries = raw_history.get("entries") if isinstance(raw_history, dict) else None
    if not isinstance(raw_history, dict) or not (
        isinstance(entries, list) and all(isinstance(entry, dict) for entry in entries)
    ):
        return HarnessPublicSessionState.model_validate(raw_state)
    state = HarnessPublicSessionState.model_validate({
        **raw_state,
        "history": {**raw_history, "entries": []},
    })
    return state.model_copy(
        update={"history": state.history.model_copy(update={"entries": entries})}
    )


def _vibe_token_usage(usage: HarnessTokenUsage | None) -> VibeTokenUsage | None:
    """Harness token usage in the client model, ignoring fields it adds (ADR 0014)."""
    if usage is None:
        return None
    return validate_backend_wire(
        VibeTokenUsage, usage.model_dump(mode="json", by_alias=True)
    )


def _preview_of(session: HarnessPublicSession, metadata: SessionMetadata | None) -> str:
    """The first prompt the app server recorded for a target Session, as a local
    Session's preview is; else the runtime's preview, which is its last reply.
    """
    if (
        metadata is not None
        and metadata.runtime == "target"
        and metadata.first_prompt_preview
    ):
        return metadata.first_prompt_preview
    return session.preview


def public_preview(preview: str) -> str:
    return project_session_message_preview(
        project_loop_preview(public_user_preview(preview))
    )


def public_session_status(status: object) -> VibePublicSessionStatus:
    raw = cast(Any, status)
    status_type = getattr(raw, "type", None)
    if status_type == "running":
        return VibeRunningSessionStatus(active_turn_id=raw.active_turn_id)
    if status_type == "blocked":
        return VibeBlockedSessionStatus(
            active_turn_id=raw.active_turn_id,
            callback_id=raw.callback_id,
            reason=raw.callback_kind,
        )
    if status_type == "failed":
        return VibeFailedSessionStatus(message=bounded_error_message(raw.message))
    if status_type == "archived":
        return VibeArchivedSessionStatus()
    return VibeIdleSessionStatus()


def public_session(
    session: HarnessPublicSession,
    cwd: str | None,
    *,
    harness: Literal["legacy", "unified"] = "unified",
    metadata: SessionMetadata | None = None,
    pins: SessionPins = _NO_SESSION_PINS,
    worktree: PublicSessionWorktree | None = None,
    scheduled_loops: Sequence[ScheduledPrompt] = (),
    goal: PublicGoal | None = None,
    started_by_session_id: str | None,
    read_only_reason: ReadOnlyReason | None = None,
) -> PublicSession:
    return PublicSession(
        id=session.id,
        root_session_id=session.root_session_id,
        parent_session_id=session.parent_session_id,
        started_by_session_id=started_by_session_id,
        title=session.title,
        preview=public_preview(_preview_of(session, metadata)),
        status=public_session_status(session.status),
        created_at=session.created_at,
        updated_at=session.updated_at,
        bumped_at=metadata_bumped_at_ms(metadata),
        pinned_at=metadata_pinned_at_ms(metadata),
        archived_at=metadata_archived_at_ms(metadata),
        is_unseen=SessionSeenState.from_metadata(metadata).is_unseen,
        cwd=cwd,
        worktree=worktree,
        model=pins.model,
        reasoning_effort=pins.reasoning_effort,
        agent=pins.agent,
        approval_policy=pins.approval_policy,
        token_usage=_vibe_token_usage(session.token_usage),
        context_usage=_vibe_token_usage(session.context_usage),
        harness=harness,
        loops=[project_scheduled_loop(loop) for loop in scheduled_loops],
        goal=goal,
        project=(
            public_session_project(metadata.project)
            if metadata is not None and metadata.project is not None
            else None
        ),
        # A session this server only reads cannot send the reply it owes.
        owes_reply=read_only_reason is None
        and metadata is not None
        and bool(metadata.owed_replies),
        retried_turn_ids=(
            list(metadata.retried_turn_ids) if metadata is not None else []
        ),
        awaiting_answer=metadata is not None
        and metadata.awaiting_answer_from is not None,
        spawned_by_session_id=(
            metadata.spawned_by_session_id if metadata is not None else None
        ),
        repository_root=metadata.repository_root if metadata is not None else None,
        checkout_root=metadata.checkout_root if metadata is not None else None,
        read_only_reason=read_only_reason,
    )


def public_session_project(project: SessionProject) -> PublicSessionProject:
    return PublicSessionProject(kind=project.kind, id=project.id)


def stored_session_project(session: PublicSession) -> SessionProject | None:
    if session.project is None:
        return None
    return SessionProject(kind=session.project.kind, id=session.project.id)


def merge_listed_sessions(
    params: SessionListParams,
    unified: Sequence[PublicSession],
    legacy: Sequence[PublicSession],
) -> list[PublicSession]:
    merged = [*unified, *legacy]
    if params.session_ids is not None:
        asked = set(params.session_ids)
        merged = [session for session in merged if session.id in asked]
    if not params.include_archived:
        merged = [session for session in merged if session.archived_at is None]
    if params.owes_reply:
        merged = [session for session in merged if session.owes_reply]
    merged.sort(key=lambda session: (session.updated_at, session.id), reverse=True)
    return merged


def claimed_project_stamps(
    projects: Sequence[LocalProject], account: LocalProjectCloudOwner | None
) -> frozenset[tuple[str, str | None]]:
    """The stamps a local project claims its sessions by: its own id, and its
    cloud backing unless another account made it. Without an account, every
    backing claims. A merged project's id needs none: the listing restamps its
    sessions to the project it went into before selecting.
    """
    claimed: set[tuple[str, str | None]] = set()
    for project in projects:
        claimed.add(("local", project.id))
        cloud = project.cloud
        if cloud is None or cloud.state != "backed":
            continue
        owner = cloud.owner
        if (
            account is None
            or owner is None
            or (owner.organization_id, owner.workspace_id, owner.user_id)
            == (account.organization_id, account.workspace_id, account.user_id)
        ):
            claimed.add(("cloud", cloud.project_id))
    return frozenset(claimed)


def select_listed_sessions(
    merged: Sequence[PublicSession],
    params: SessionListParams,
    claimed_projects: frozenset[tuple[str, str | None]] = frozenset(),
) -> list[PublicSession]:
    """What a listing keeps of ``merged``, in its order. ``claimed_projects``
    holds the stamps of the local projects, for ``projectless``.
    """
    projects = _project_keys(params.projects)
    excluded_ids = frozenset(params.exclude_session_ids or ())
    starters = None if params.started_by is None else frozenset(params.started_by)
    selected = [
        session
        for session in merged
        if session.id not in excluded_ids
        and (params.pinned is None or (session.pinned_at is not None) is params.pinned)
        and (params.unseen is None or session.is_unseen is params.unseen)
        and (not params.has_cwd or bool(session.cwd))
        and (starters is None or session.started_by_session_id in starters)
        and (projects is None or _project_key(session.project) in projects)
        and not (
            params.projectless and _project_key(session.project) in claimed_projects
        )
    ]
    if params.order != "updated":
        selected.sort(
            key=lambda session: listed_order_key(session, params.order), reverse=True
        )
    return selected


def sessions_using_folders(
    sessions: Sequence[PublicSession], folders: Sequence[str]
) -> list[PublicSession]:
    """The sessions whose folder is one of ``folders`` or inside one, with links
    resolved on both sides. Reads the disk: one resolution per distinct folder,
    about 40-50 ms for 575 distinct folders. Matching paths as written first
    would not be safe, since a link in any part of a folder can lead inside.
    """
    roots = [_resolved_or_as_written(folder) for folder in folders]
    resolved: dict[str, Path] = {}

    def uses_one(cwd: str) -> bool:
        if cwd not in resolved:
            resolved[cwd] = _resolved_or_as_written(cwd)
        return any(resolved[cwd].is_relative_to(root) for root in roots)

    return [session for session in sessions if session.cwd and uses_one(session.cwd)]


def _resolved_or_as_written(folder: str) -> Path:
    """One folder that cannot be resolved, such as a link loop, one this user
    cannot read or an unknown user's home, is compared as written rather than
    failing the listing.
    """
    try:
        return Path(folder).expanduser().resolve()
    except (OSError, RuntimeError):
        return Path(folder)


def listed_order_key(
    session: PublicSession, order: SessionListOrder
) -> tuple[int, int, str]:
    """A listing is sorted by this, descending."""
    if order == "bumped":
        bumped_at = session.bumped_at if session.bumped_at is not None else 0
        return (bumped_at, session.created_at, session.id)
    if order == "pinned":
        pinned_at = session.pinned_at if session.pinned_at is not None else -1
        return (pinned_at, 0, session.id)
    return (session.updated_at, 0, session.id)


@dataclass(frozen=True, slots=True)
class ListedSessionPage:
    items: list[PublicSession]
    next_cursor: str | None
    total: int


@dataclass(frozen=True, slots=True)
class _ListedSessionGroup:
    visible_members: list[PublicSession]
    sort_key: tuple[int, int, str]
    sort_session: PublicSession


def _matches_scope(
    session: PublicSession,
    params: SessionListParams,
    projects: frozenset[tuple[str, str | None]] | None,
    claimed_projects: frozenset[tuple[str, str | None]],
) -> bool:
    return (
        (not params.has_cwd or bool(session.cwd))
        and (projects is None or _project_key(session.project) in projects)
        and not (
            params.projectless and _project_key(session.project) in claimed_projects
        )
    )


def _tree_preorder(
    root: PublicSession,
    children_of: Mapping[str, list[PublicSession]],
    child_order: SessionListOrder,
) -> list[PublicSession]:
    ordered: list[PublicSession] = []
    visited: set[str] = set()
    stack = [root]
    while stack:
        current = stack.pop()
        if current.id in visited:
            continue
        visited.add(current.id)
        ordered.append(current)
        children = sorted(
            children_of.get(current.id, ()),
            key=lambda session: listed_order_key(session, child_order),
        )
        stack.extend(children)
    return ordered


def _resolve_root_id(
    session: PublicSession,
    by_id: Mapping[str, PublicSession],
    order: SessionListOrder,
    starters: frozenset[str] | None = None,
) -> str:
    if session.archived_at is not None:
        return session.id
    path: list[PublicSession] = [session]
    seen_at: dict[str, int] = {session.id: 0}
    current = session
    while current.started_by_session_id is not None:
        if starters is not None and current.started_by_session_id in starters:
            return current.id
        starter = by_id.get(current.started_by_session_id)
        if starter is None or starter.archived_at is not None:
            return current.id
        if starter.id in seen_at:
            cycle = path[seen_at[starter.id] :]
            return max(cycle, key=lambda item: listed_order_key(item, order)).id
        seen_at[starter.id] = len(path)
        path.append(starter)
        current = starter
    return current.id


def _matches_root_filters(
    session: PublicSession, params: SessionListParams, starters: frozenset[str] | None
) -> bool:
    return (params.unseen is None or session.is_unseen is params.unseen) and (
        starters is None or session.started_by_session_id in starters
    )


def _pinned_groups(
    all_visible: Sequence[PublicSession],
    params: SessionListParams,
    starters: frozenset[str] | None,
    projects: frozenset[tuple[str, str | None]] | None,
    claimed_projects: frozenset[tuple[str, str | None]],
    child_order: SessionListOrder,
) -> list[list[PublicSession]]:
    children_of: dict[str, list[PublicSession]] = {}
    for session in all_visible:
        if (
            session.archived_at is None
            and session.pinned_at is None
            and session.started_by_session_id is not None
            and _matches_scope(session, params, projects, claimed_projects)
        ):
            children_of.setdefault(session.started_by_session_id, []).append(session)
    return [
        [session]
        if session.archived_at is not None
        else _tree_preorder(session, children_of, child_order)
        for session in all_visible
        if session.pinned_at is not None
        and _matches_scope(session, params, projects, claimed_projects)
        and _matches_root_filters(session, params, starters)
    ]


def _unpinned_groups(
    all_visible: Sequence[PublicSession],
    params: SessionListParams,
    starters: frozenset[str] | None,
    projects: frozenset[tuple[str, str | None]] | None,
    claimed_projects: frozenset[tuple[str, str | None]],
    child_order: SessionListOrder,
) -> list[list[PublicSession]]:
    eligible = [
        session
        for session in all_visible
        if (params.pinned is None or session.pinned_at is None)
        and _matches_scope(session, params, projects, claimed_projects)
    ]
    eligible_by_id = {session.id: session for session in eligible}
    root_ids: dict[str, str] = {}
    members_by_root: dict[str, list[PublicSession]] = {}
    for session in eligible:
        root_id = _resolve_root_id(session, eligible_by_id, params.order, starters)
        root_ids[session.id] = root_id
        members_by_root.setdefault(root_id, []).append(session)
    raw_groups: list[list[PublicSession]] = []
    for root_id, members in members_by_root.items():
        root = eligible_by_id[root_id]
        if not _matches_root_filters(root, params, starters):
            continue
        if root.archived_at is not None:
            raw_groups.append([root])
            continue
        children_of: dict[str, list[PublicSession]] = {}
        for member in members:
            if member.id == root_id or member.archived_at is not None:
                continue
            parent_id = member.started_by_session_id
            if parent_id is not None and root_ids.get(parent_id) == root_id:
                children_of.setdefault(parent_id, []).append(member)
        raw_groups.append(_tree_preorder(root, children_of, child_order))
    return raw_groups


def _select_listed_groups(
    merged: Sequence[PublicSession],
    params: SessionListParams,
    claimed_projects: frozenset[tuple[str, str | None]] = frozenset(),
) -> list[_ListedSessionGroup]:
    projects = _project_keys(params.projects)
    excluded_ids = frozenset(params.exclude_session_ids or ())
    starters = None if params.started_by is None else frozenset(params.started_by)
    all_visible = [
        session for session in merged if not params.has_cwd or bool(session.cwd)
    ]
    child_order: SessionListOrder = (
        "bumped" if params.order == "pinned" else params.order
    )
    raw_groups = (
        _pinned_groups(
            all_visible, params, starters, projects, claimed_projects, child_order
        )
        if params.pinned is True
        else _unpinned_groups(
            all_visible, params, starters, projects, claimed_projects, child_order
        )
    )
    groups: list[_ListedSessionGroup] = []
    for members in raw_groups:
        visible = [member for member in members if member.id not in excluded_ids]
        if not visible:
            continue
        sort_session = max(
            members, key=lambda session: listed_order_key(session, params.order)
        )
        groups.append(
            _ListedSessionGroup(
                visible_members=visible,
                sort_key=listed_order_key(sort_session, params.order),
                sort_session=sort_session,
            )
        )
    groups.sort(key=lambda group: group.sort_key, reverse=True)
    return groups


def encode_listed_cursor(session: PublicSession, params: SessionListParams) -> str:
    """A cursor naming ``session``'s place in a listing sorted by ``params.order``.

    It holds the order alone: its key places a page in any selection sorted by
    it, so a selection that changed between pages, such as a project that got
    a cloud backing, goes on where it was.
    """
    payload: dict[str, object] = {
        "order": params.order,
        "after": listed_order_key(session, params.order),
    }
    if params.include_started_sessions:
        payload["grouped"] = True
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()


def _decode_listed_cursor(params: SessionListParams) -> tuple[int, int, str] | None:
    if params.cursor is None:
        return None
    try:
        cursor = json.loads(base64.urlsafe_b64decode(params.cursor))
        first, second, session_id = cursor["after"]
        after = (int(first), int(second), str(session_id))
        order = _LISTING_ORDER.validate_python(cursor["order"])
        raw_grouped = cursor.get("grouped", False)
        if not isinstance(raw_grouped, bool):
            raise TypeError("grouped must be a bool")
    except (ValueError, TypeError, KeyError, UnicodeDecodeError) as exc:
        raise _cursor_refused(
            SESSION_LIST_CURSOR_INVALID, "That cursor cannot be read."
        ) from exc
    if order != params.order:
        raise _cursor_refused(
            SESSION_LIST_CURSOR_MISMATCH,
            f"That cursor walks the {order} order, not {params.order}; list again without it.",
        )
    if raw_grouped != params.include_started_sessions:
        raise _cursor_refused(
            SESSION_LIST_CURSOR_MISMATCH,
            "That cursor walks a different grouping; list again without it.",
        )
    return after


def listed_cursor_index(
    selected: Sequence[PublicSession], params: SessionListParams
) -> int:
    """Where the page after ``params.cursor`` starts in ``selected``.

    The cursor names the previous page's last item by its sort key, so the walk
    goes on past it even when that item has left the listing since. A cursor
    of another order is refused, and so is one this server cannot read.
    """
    after = _decode_listed_cursor(params)
    if after is None:
        return 0
    for index, session in enumerate(selected):
        if listed_order_key(session, params.order) < after:
            return index
    return len(selected)


def paginate_listed_sessions(
    merged: Sequence[PublicSession],
    params: SessionListParams,
    claimed_projects: frozenset[tuple[str, str | None]] = frozenset(),
) -> ListedSessionPage:
    if not params.include_started_sessions:
        selected = select_listed_sessions(merged, params, claimed_projects)
        start = listed_cursor_index(selected, params)
        page = selected[start : start + params.limit]
        return ListedSessionPage(
            items=page,
            next_cursor=(
                encode_listed_cursor(page[-1], params)
                if start + len(page) < len(selected) and page
                else None
            ),
            total=len(selected),
        )

    groups = _select_listed_groups(merged, params, claimed_projects)
    after = _decode_listed_cursor(params)
    start = 0
    if after is not None:
        start = next(
            (index for index, group in enumerate(groups) if group.sort_key < after),
            len(groups),
        )
    page_groups = groups[start : start + params.limit]
    items = [session for group in page_groups for session in group.visible_members]
    return ListedSessionPage(
        items=items,
        next_cursor=(
            encode_listed_cursor(page_groups[-1].sort_session, params)
            if start + len(page_groups) < len(groups) and page_groups
            else None
        ),
        total=sum(len(group.visible_members) for group in groups),
    )


_LISTING_ORDER: Final = TypeAdapter(SessionListOrder)


def _cursor_refused(
    reason: SessionListCursorRefusal, message: str
) -> SessionBackendError:
    return SessionBackendError(
        ProtocolErrorCode.INVALID_PARAMS, message, {"reason": reason}
    )


def _project_keys(
    projects: Sequence[PublicSessionProject] | None,
) -> frozenset[tuple[str, str | None]] | None:
    if projects is None:
        return None
    return frozenset((project.kind, project.id) for project in projects)


def _project_key(project: PublicSessionProject | None) -> tuple[str, str | None] | None:
    return None if project is None else (project.kind, project.id)


def project_scheduled_loop(loop: ScheduledPrompt) -> ScheduledLoop:
    return ScheduledLoop(
        id=loop.id,
        prompt=loop.prompt,
        interval_seconds=loop.interval_seconds,
        cron=loop.cron,
        next_fire_at=loop.next_fire_at,
        paused=loop.paused,
    )


_BUDGET_STOP_REASONS: Final = frozenset(get_args(BudgetStopReason))
# The runtime's reason for an interrupt a client asked for.
CLIENT_INTERRUPT: Final = "client interrupt"
USER_STOP_INTERRUPT: Final = "Stopped by user"
# The reason of the interrupt that carries out a "cancel the Turn" approval answer.
APPROVAL_CANCEL_TURN_REASON: Final = "approval cancel_turn"
# Interrupts the user asked for. A restart or a disconnect is not one.
USER_INTERRUPT_REASONS: Final = frozenset({
    CLIENT_INTERRUPT,
    USER_STOP_INTERRUPT,
    APPROVAL_CANCEL_TURN_REASON,
})


def public_turn(turn: object) -> PublicTurn:
    raw = cast(Any, turn)
    error = getattr(raw, "error", None)
    reason = getattr(raw, "reason", None)
    return PublicTurn(
        id=raw.id,
        session_id=raw.session_id,
        status=PublicTurnStatus(str(raw.status)),
        started_at=raw.started_at,
        completed_at=getattr(raw, "completed_at", None),
        error=_public_turn_error(error),
        stop_reason=getattr(raw, "stop_reason", None),
        budget_stop_reason=reason if reason in _BUDGET_STOP_REASONS else None,
        queue_item_id=getattr(raw, "queue_item_id", None),
        input_entry_id=getattr(raw, "input_entry_id", None),
        skip_reason=getattr(raw, "skip_reason", None),
        reject_reason=getattr(raw, "reject_reason", None),
    )


def interrupted_by_user(turn: object) -> bool:
    """Whether a Runtime-format Turn ended on an interrupt the user asked for."""
    raw = cast(Any, turn)
    return (
        str(getattr(raw, "status", "")) == "interrupted"
        and getattr(raw, "reason", None) in USER_INTERRUPT_REASONS
    )


def public_turn_queue(queue: object) -> PublicTurnQueue:
    raw = cast(Any, queue)
    projected = project_loop_queue(
        validate_backend_wire(
            PublicTurnQueue, raw.model_dump(mode="json", by_alias=True)
        )
    )
    return projected.model_copy(
        update={
            "items": [
                item.model_copy(
                    update={
                        "entries": [
                            _project_queued_entry(entry)
                            for entry in item.entries
                            if not is_invoked_skill_context_entry(entry)
                            and not is_plugin_hint_context_entry(entry)
                        ]
                    }
                )
                for item in projected.items
            ]
        }
    )


def _project_queued_entry(
    entry: TurnContextInputEntry | TurnUserInputEntry,
) -> TurnContextInputEntry | TurnUserInputEntry:
    if not isinstance(entry, TurnUserInputEntry):
        return entry
    entry = entry.model_copy(
        update={
            "content": public_session_message_content(
                entry.content,
                is_session_message(entry.annotations.vibe_user_display_content),
            )
        }
    )
    display_names = skill_invocation_display_names(
        entry.annotations.vibe_user_display_content
    )
    public_annotations = entry.annotations.model_copy(
        update={
            "vibe_user_display_content": without_skill_invocation_display(
                entry.annotations.vibe_user_display_content
            )
        }
    )
    texts = [
        block.text if isinstance(block, SessionTextContentBlock) else None
        for block in entry.content
    ]
    display = entry.annotations.vibe_user_display_content
    payloads = invoked_skill_payloads(
        texts, display_names, selected_skill_display_names(display)
    )
    indices = {index for index, _name in payloads} | plugin_hint_indices(texts, display)
    return entry.model_copy(
        update={
            "content": [
                block
                for index, block in enumerate(entry.content)
                if index not in indices
            ],
            "annotations": public_annotations,
        }
    )


def _public_turn_error(error: object | None) -> PublicError | None:
    if error is None:
        return None
    raw_error = cast(Any, error)
    public_error = validate_backend_wire(
        PublicError, raw_error.model_dump(mode="json", by_alias=True)
    )
    public_error = public_error.model_copy(
        update={"message": bounded_error_message(public_error.message)}
    )
    # The Harness has its own error vocabulary; clients only know TurnErrorCode.
    mapped = _HARNESS_ERROR_CODES.get(str(public_error.code))
    if public_error.code == "model_stream_failed":
        details = public_error.details if isinstance(public_error.details, dict) else {}
        status = details.get("httpStatus")
        if isinstance(status, int):
            mapped = _STREAM_FAILURE_CODES.get(status, mapped)
    if mapped:
        public_error = public_error.model_copy(update={"code": mapped})
    return public_error


def turns_list_response(
    turns: list[PublicTurn], params: SessionTurnsListParams
) -> SessionTurnsListResponse:
    if params.sort_direction == "backward":
        if params.cursor is None:
            page = turns[-params.limit :]
            first_index = max(0, len(turns) - len(page))
        else:
            end = next(
                (index for index, turn in enumerate(turns) if turn.id == params.cursor),
                0,
            )
            first_index = max(0, end - params.limit)
            page = turns[first_index:end]
        last_index = first_index + len(page) - 1
    else:
        first_index = (
            0
            if params.cursor is None
            else next(
                (
                    index + 1
                    for index, turn in enumerate(turns)
                    if turn.id == params.cursor
                ),
                len(turns),
            )
        )
        page = turns[first_index : first_index + params.limit]
        last_index = first_index + len(page) - 1
    next_cursor = page[0].id if page and first_index > 0 else None
    previous_cursor = page[-1].id if page and last_index < len(turns) - 1 else None
    if params.sort_direction == "forward":
        next_cursor, previous_cursor = previous_cursor, next_cursor
    return SessionTurnsListResponse(
        items=page, next_cursor=next_cursor, previous_cursor=previous_cursor
    )


def turns_from_history(
    history: Sequence[PublicHistoryEntry], session_id: str
) -> list[PublicTurn]:
    turns: dict[str, PublicTurn] = {}
    for entry in history:
        if entry.turn_id is None:
            continue
        previous = turns.get(entry.turn_id)
        input_entry_id = (
            entry.input_entry_id
            if entry.input_entry_id is not None
            else previous.input_entry_id
            if previous is not None
            else None
        )
        turns[entry.turn_id] = PublicTurn(
            id=entry.turn_id,
            session_id=session_id,
            status=PublicTurnStatus.COMPLETED,
            started_at=entry.created_at if previous is None else previous.started_at,
            completed_at=entry.updated_at,
            input_entry_id=input_entry_id,
        )
    return list(turns.values())


class ManualShellEffect:
    """The ``shell`` history entry behind one manual `!` command.

    ``EventProjector`` already owns the shape of an effect entry and the patches
    that advance it -- ``TurnController`` drives it exactly this way for the
    legacy backend. One projector per command is enough here, because a manual
    command is the only thing the Host ever writes into a Unified timeline.
    """

    def __init__(self, projector: EventProjector, entry_id: str) -> None:
        self._projector = projector
        self._entry_id = entry_id
        self._output: list[str] = []
        self._terminal_state: EffectState | None = None

    @property
    def output_text(self) -> str:
        return "".join(self._output)

    def start(self, detail: EffectDetail) -> HistoryEntryAdded:
        self._projector.start_effect(self._entry_id, title="shell", detail=detail)
        return HistoryEntryAdded(self._entry)

    def append_output(self, chunk: str) -> HistoryEntryUpdated:
        self._output.append(chunk)
        previous = self._entry
        return self._updated(
            previous, self._projector.append_effect_output(self._entry_id, chunk)
        )

    def complete(self, state: EffectState) -> HistoryEntryUpdated:
        previous = self._entry
        self._terminal_state = state
        return self._updated(
            previous, self._projector.complete_effect(self._entry_id, state)
        )

    @property
    def entry(self) -> PublicEffectEntry:
        """The entry in its current, terminal-when-completed form."""
        return cast(PublicEffectEntry, self._entry)

    @property
    def record(self) -> PublicEffectEntry:
        """The completed entry with the full terminal state, before the client cap.

        The store applies its own, tighter model-output limit; recording the
        client-capped state instead could leave it nothing structured to cap.
        """
        if self._terminal_state is None:
            return self.entry
        return self.entry.model_copy(update={"state": self._terminal_state})

    @property
    def _entry(self) -> PublicHistoryEntry:
        return self._projector.history[-1]

    def _updated(
        self, previous: PublicHistoryEntry, update: ProjectedUpdate
    ) -> HistoryEntryUpdated:
        params = cast(HistoryEntryUpdatedParams, update.params)
        return HistoryEntryUpdated(
            previous=previous, entry=self._entry, patch=params.patch
        )


def event_envelope(event: object, event_id: int) -> SessionBackendEvent:
    emitted_at = now_ms()
    params: ProtocolModel
    if isinstance(event, HistoryEntryAdded):
        method = "history/entryAdded"
        session_id = event.entry.session_id
        params = HistoryEntryAddedParams(
            event_id=event_id,
            session_id=session_id,
            emitted_at=emitted_at,
            turn_id=event.entry.turn_id,
            entry=event.entry,
        )
    elif isinstance(event, HistoryEntryUpdated):
        method = "history/entryUpdated"
        session_id = event.entry.session_id
        params = HistoryEntryUpdatedParams(
            event_id=event_id,
            session_id=session_id,
            emitted_at=emitted_at,
            turn_id=event.entry.turn_id,
            entry_id=event.entry.id,
            patch=event.patch,
        )
    elif isinstance(event, SessionUpdated):
        method = "session/updated"
        session_id = event.session.id
        params = SessionUpdatedParams(
            event_id=event_id,
            session_id=session_id,
            emitted_at=emitted_at,
            patch=event.patch,
        )
    elif isinstance(event, TurnStarted | TurnCompleted):
        started = isinstance(event, TurnStarted)
        method = "turn/started" if started else "turn/completed"
        session_id = event.turn.session_id
        params = (TurnStartedParams if started else TurnCompletedParams)(
            event_id=event_id,
            session_id=session_id,
            emitted_at=emitted_at,
            turn=event.turn,
        )
    elif isinstance(event, TurnSteered):
        method = "turn/steered"
        session_id = event.session_id
        params = TurnSteeredParams(
            event_id=event_id,
            session_id=session_id,
            emitted_at=emitted_at,
            turn_id=event.turn_id,
            message_entry_id=event.message_entry_id,
            delivery_id=event.delivery_id,
        )
    elif isinstance(event, StatsUpdated):
        method = "session/statsUpdated"
        session_id = event.params.session_id
        params = event.params.model_copy(update={"event_id": event_id})
    elif isinstance(event, ArtifactCreated | ArtifactUpdated):
        created = isinstance(event, ArtifactCreated)
        method = "artifacts/created" if created else "artifacts/updated"
        session_id = event.artifact.session_id
        params = (ArtifactCreatedParams if created else ArtifactUpdatedParams)(
            event_id=event_id,
            session_id=session_id,
            emitted_at=emitted_at,
            artifact=event.artifact,
        )
    elif isinstance(event, ArtifactDismissed):
        method = "artifacts/dismissed"
        session_id = event.artifact.session_id
        params = ArtifactDismissedParams(
            event_id=event_id,
            session_id=session_id,
            emitted_at=emitted_at,
            artifact=event.artifact,
        )
    else:
        raise TypeError(f"Unsupported app-server event: {event!r}")
    return SessionBackendEvent(
        event=event,
        method=method,
        params=params,
        session_id=session_id,
        event_id=event_id,
    )


def with_history_entry(
    state: PublicSessionState, entry: PublicHistoryEntry
) -> PublicSessionState:
    history = state.history or []
    if any(existing.id == entry.id for existing in history):
        history = [
            entry if existing.id == entry.id else existing for existing in history
        ]
    else:
        history = [*history, entry]
    return state.model_copy(update={"history": history})


def snapshot_event(state: PublicSessionState) -> SessionBackendEvent:
    params = SessionSnapshotParams(
        event_id=state.event_id,
        session_id=state.session.id,
        emitted_at=now_ms(),
        state=state,
    )
    return SessionBackendEvent(
        event=SessionSnapshot(state),
        method="session/snapshot",
        params=params,
        session_id=state.session.id,
        event_id=state.event_id,
    )


def retrying_event(session_id: str, retrying: PublicRetryState) -> SessionBackendEvent:
    params = TurnRetryingParams(
        session_id=session_id, category=retrying.category, detail=retrying.detail
    )
    return SessionBackendEvent(
        event=TurnRetrying(params),
        method="turn/retrying",
        params=params,
        session_id=session_id,
    )


def turn_queue_event_envelope(
    queue: PublicTurnQueue, event_id: int, session_id: str
) -> SessionBackendEvent:
    params = TurnQueueUpdatedParams(
        event_id=event_id, session_id=session_id, emitted_at=now_ms(), queue=queue
    )
    return SessionBackendEvent(
        event=TurnQueueUpdated(queue),
        method="turn/queueUpdated",
        params=params,
        session_id=session_id,
        event_id=event_id,
    )


__all__ = [
    "HISTORY_PAGE_WINDOW",
    "HistoryProjections",
    "HistoryWindows",
    "ListedSessionPage",
    "ManualShellEffect",
    "ProjectedHistory",
    "SessionPins",
    "claimed_project_stamps",
    "display_roots_for",
    "encode_listed_cursor",
    "event_envelope",
    "harness_event_watermark",
    "harness_probe_read_params",
    "is_legacy_stop",
    "lease_holder",
    "listed_cursor_index",
    "merge_listed_sessions",
    "metadata_archived_at_ms",
    "metadata_bumped_at_ms",
    "metadata_pinned_at_ms",
    "paginate_listed_sessions",
    "project_older_page",
    "project_scheduled_loop",
    "public_preview",
    "public_session",
    "public_session_project",
    "public_session_status",
    "public_turn",
    "public_turn_queue",
    "published_harness_state",
    "read_response",
    "read_widening_window",
    "retrying_event",
    "select_listed_sessions",
    "sessions_using_folders",
    "snapshot_event",
    "stored_session_project",
    "turn_queue_event_envelope",
    "turns_from_history",
    "turns_list_response",
    "with_app_server_entries",
    "with_callbacks_in_history",
    "with_history_entry",
    "without_probe",
]
