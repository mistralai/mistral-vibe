"""Run Vibe's own tools inside a Unified Harness session.

Todo semantics come from the legacy tool's own module so the two harnesses cannot
drift; only the storage differs, and the list is deliberately not carried across
compaction -- durable notes belong in the scratchpad, which the agent reads back.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Container, Mapping, Sequence
from functools import partial
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, JsonValue, ValidationError

from mistralai_vibe_local_harness.protocol import (  # pyright: ignore[reportMissingImports]
    RustProvidedToolDefinition,
    RustToolGroupDefinition,
)

if TYPE_CHECKING:
    # Deferred, unlike `protocol` above: this subpackage pulls in `mcp` and
    # `mistralai`, which `test_importing_app_server_local_does_not_import_mcp_package`
    # keeps off the CLI's startup path.
    from mistralai_vibe_local_harness.vibe import (  # pyright: ignore[reportMissingImports]
        ToolApprovalMode,
    )
    from vibe.core.config import VibeConfigSchema

from vibe.app_server._compact_context import (
    COMPACT_CONTEXT_TOOL_DESCRIPTION,
    COMPACT_CONTEXT_TOOL_NAME,
    CompactContextArgs,
    CompactContextError,
    CompactContextResult,
    ContextCompactionParker,
    run_compact_context,
)
from vibe.app_server._cron import (
    CRON_TOOL_DESCRIPTION,
    CRON_TOOL_NAME,
    CronArgs,
    CronResult,
    cron_input_schema,
    cron_operation,
    run_cron,
)
from vibe.app_server._enter_worktree import (
    ENTER_WORKTREE_TOOL_DESCRIPTION,
    ENTER_WORKTREE_TOOL_NAME,
    EnterWorktreeArgs,
    EnterWorktreeError,
    EnterWorktreeResult,
    WorktreeEnterer,
    run_enter_worktree,
)
from vibe.app_server._goal import (
    CREATE_GOAL_TOOL_DESCRIPTION,
    CREATE_GOAL_TOOL_NAME,
    GET_GOAL_TOOL_DESCRIPTION,
    GET_GOAL_TOOL_NAME,
    GOAL_TOOL_NAMES,
    UPDATE_GOAL_TOOL_DESCRIPTION,
    UPDATE_GOAL_TOOL_NAME,
    CreateGoalArgs,
    GetGoalArgs,
    GoalController,
    GoalToolResult,
    UpdateGoalArgs,
)
from vibe.app_server._goal_state import GoalError
from vibe.app_server._goal_store import GoalStoreError
from vibe.app_server._pr_archive_on_merge import (
    SET_PR_ARCHIVE_ON_MERGE_TOOL_DESCRIPTION,
    SET_PR_ARCHIVE_ON_MERGE_TOOL_NAME,
    PrArchiveOnMergeSetter,
    SetPrArchiveOnMergeArgs,
    SetPrArchiveOnMergeResult,
)
from vibe.app_server._pr_attach import (
    ATTACH_PULL_REQUEST_TOOL_DESCRIPTION,
    ATTACH_PULL_REQUEST_TOOL_NAME,
    DETACH_PULL_REQUEST_TOOL_DESCRIPTION,
    DETACH_PULL_REQUEST_TOOL_NAME,
    AttachPullRequestArgs,
    AttachPullRequestResult,
    DetachPullRequestArgs,
    DetachPullRequestResult,
    PullRequestAttacher,
    PullRequestDetacher,
)
from vibe.app_server._pr_auto_fix import (
    SET_PR_AUTO_FIX_TOOL_DESCRIPTION,
    SET_PR_AUTO_FIX_TOOL_NAME,
    PrAutoFixSetter,
    PullRequestToolError,
    SetPrAutoFixArgs,
    SetPrAutoFixResult,
)
from vibe.app_server._pr_auto_merge import (
    SET_PR_AUTO_MERGE_TOOL_DESCRIPTION,
    SET_PR_AUTO_MERGE_TOOL_NAME,
    PrAutoMergeSetter,
    SetPrAutoMergeArgs,
    SetPrAutoMergeResult,
)
from vibe.app_server._project_moves import (
    LIST_PROJECTS_TOOL_DESCRIPTION,
    LIST_PROJECTS_TOOL_NAME,
    MOVE_TO_PROJECT_TOOL_DESCRIPTION,
    MOVE_TO_PROJECT_TOOL_NAME,
    PROJECT_TOOL_NAMES,
    ListProjectsArgs,
    ListProjectsResult,
    MoveToProjectArgs,
    MoveToProjectResult,
    ProjectLister,
    ProjectMoveError,
    ProjectMover,
)
from vibe.app_server._session_hosts import SessionHosts
from vibe.app_server._session_peers import (
    ARCHIVE_SESSIONS_TOOL_DESCRIPTION,
    ARCHIVE_SESSIONS_TOOL_NAME,
    LIST_SESSIONS_TOOL_DESCRIPTION,
    LIST_SESSIONS_TOOL_NAME,
    MARK_SESSIONS_SEEN_TOOL_DESCRIPTION,
    MARK_SESSIONS_SEEN_TOOL_NAME,
    PIN_SESSIONS_TOOL_DESCRIPTION,
    PIN_SESSIONS_TOOL_NAME,
    READ_SESSION_TOOL_DESCRIPTION,
    READ_SESSION_TOOL_NAME,
    RENAME_SESSION_TOOL_DESCRIPTION,
    RENAME_SESSION_TOOL_NAME,
    REQUEST_ANSWER_TOOL_DESCRIPTION,
    REQUEST_ANSWER_TOOL_NAME,
    RESTORE_SESSIONS_TOOL_DESCRIPTION,
    RESTORE_SESSIONS_TOOL_NAME,
    SEND_TO_SESSION_TOOL_DESCRIPTION,
    SEND_TO_SESSION_TOOL_NAME,
    ArchiveSessionsArgs,
    ArchiveSessionsResult,
    ArchiveWhenTurnEnds,
    HopsOf,
    ListSessionsArgs,
    MarkSessionsSeenArgs,
    PaceHops,
    PeerContext,
    PinSessionsArgs,
    ReadSessionArgs,
    RenameSessionArgs,
    RequestAnswerArgs,
    RequestAnswerResult,
    RestoreSessionsArgs,
    SenderOf,
    SendToSessionArgs,
    SessionPeerError,
    SessionPeers,
    StartedSessions,
    StarterOf,
    TurnOwesReplyTo,
    TurnRequestAnswer,
    TurnStarts,
    log_timeout,
    run_archive_sessions,
    run_list_sessions,
    run_mark_sessions_seen,
    run_pin_sessions,
    run_read_session,
    run_rename_session,
    run_request_answer,
    run_restore_sessions,
    run_send_to_session,
)
from vibe.app_server._session_spawn import (
    START_SESSION_TOOL_DESCRIPTION,
    START_SESSION_TOOL_NAME,
    SessionOriginResolver,
    SessionSpawner,
    SessionSpawnError,
    SpawnModel,
    StartSessionArgs,
    StartSessionResult,
    run_start_session,
    start_session_input_schema,
)
from vibe.app_server._tool_calls import (
    ToolCall,
    ToolFailed,
    ToolOutcome,
    ToolRunner,
    ToolRunnerFactory,
    ToolSucceeded,
)
from vibe.app_server._unified_scheduled_loops import (
    ScheduledLoopStoreError,
    UnifiedScheduledLoops,
)
from vibe.app_server._unified_scratchpad import (
    SCRATCHPAD_TOOL_DESCRIPTION,
    SCRATCHPAD_TOOL_NAME,
    ScratchpadArgs,
    ScratchpadResult,
    run_scratchpad,
    scratchpad_dir,
)
from vibe.app_server.protocol import (
    SessionPeerListResponse,
    SessionPeerMarkSeenResponse,
    SessionPeerPinResponse,
    SessionPeerReadResponse,
    SessionPeerRenameResponse,
    SessionPeerRestoreResponse,
    SessionPeerSendResponse,
)
from vibe.app_server.web_tools import (
    WEB_FETCH_TOOL_DESCRIPTION,
    WEB_FETCH_TOOL_NAME,
    WEB_SEARCH_TOOL_NAME,
    WebFetchError,
    WebSearchError,
    WebSearchExecutor,
    format_web_search_model_text,
    resolved_web_fetch_config,
    run_web_fetch,
    web_search_tool_description,
)
from vibe.core.loop import LoopError
from vibe.core.tools.builtins.todo import (
    Todo,
    TodoArgs,
    TodoConfig,
    TodoItem,
    TodoResult,
    read_todos,
    write_todos,
)
from vibe.core.tools.builtins.web_fetch import (
    WebFetchArgs,
    WebFetchConfig,
    WebFetchResult,
)
from vibe.core.tools.builtins.web_search import WebSearchArgs, WebSearchResult
from vibe.core.tools.models import ToolPermission
from vibe.core.utils.matching import name_matches
from vibe.observability.logging import logger

VIBE_TOOL_GROUP = "vibe"

USER_QUESTION_GROUP = "ui"
USER_QUESTION = f"{USER_QUESTION_GROUP}.ask_user_question"
"""The tool that asks the user a question, which a client answers."""

TODO_TOOL_NAME = "todo"

# Routes the Runtime gates by, mapped to the names Vibe configures the tools under,
# so the permission resolver reads `[tools.todo]` for `vibe.todo`.
VIBE_PROVIDED_TOOL_NAMES = {
    f"{VIBE_TOOL_GROUP}.{TODO_TOOL_NAME}": TODO_TOOL_NAME,
    f"{VIBE_TOOL_GROUP}.{CRON_TOOL_NAME}": CRON_TOOL_NAME,
    f"{VIBE_TOOL_GROUP}.{START_SESSION_TOOL_NAME}": START_SESSION_TOOL_NAME,
    f"{VIBE_TOOL_GROUP}.{LIST_SESSIONS_TOOL_NAME}": LIST_SESSIONS_TOOL_NAME,
    f"{VIBE_TOOL_GROUP}.{READ_SESSION_TOOL_NAME}": READ_SESSION_TOOL_NAME,
    f"{VIBE_TOOL_GROUP}.{RENAME_SESSION_TOOL_NAME}": RENAME_SESSION_TOOL_NAME,
    f"{VIBE_TOOL_GROUP}.{SEND_TO_SESSION_TOOL_NAME}": SEND_TO_SESSION_TOOL_NAME,
    f"{VIBE_TOOL_GROUP}.{REQUEST_ANSWER_TOOL_NAME}": REQUEST_ANSWER_TOOL_NAME,
    f"{VIBE_TOOL_GROUP}.{ARCHIVE_SESSIONS_TOOL_NAME}": ARCHIVE_SESSIONS_TOOL_NAME,
    f"{VIBE_TOOL_GROUP}.{RESTORE_SESSIONS_TOOL_NAME}": RESTORE_SESSIONS_TOOL_NAME,
    **{f"{VIBE_TOOL_GROUP}.{name}": name for name in GOAL_TOOL_NAMES},
    f"{VIBE_TOOL_GROUP}.{MARK_SESSIONS_SEEN_TOOL_NAME}": MARK_SESSIONS_SEEN_TOOL_NAME,
    f"{VIBE_TOOL_GROUP}.{PIN_SESSIONS_TOOL_NAME}": PIN_SESSIONS_TOOL_NAME,
    f"{VIBE_TOOL_GROUP}.{ENTER_WORKTREE_TOOL_NAME}": ENTER_WORKTREE_TOOL_NAME,
    f"{VIBE_TOOL_GROUP}.{COMPACT_CONTEXT_TOOL_NAME}": COMPACT_CONTEXT_TOOL_NAME,
    f"{VIBE_TOOL_GROUP}.{LIST_PROJECTS_TOOL_NAME}": LIST_PROJECTS_TOOL_NAME,
    f"{VIBE_TOOL_GROUP}.{MOVE_TO_PROJECT_TOOL_NAME}": MOVE_TO_PROJECT_TOOL_NAME,
    f"{VIBE_TOOL_GROUP}.{SET_PR_AUTO_FIX_TOOL_NAME}": SET_PR_AUTO_FIX_TOOL_NAME,
    f"{VIBE_TOOL_GROUP}.{SET_PR_ARCHIVE_ON_MERGE_TOOL_NAME}": (
        SET_PR_ARCHIVE_ON_MERGE_TOOL_NAME
    ),
    f"{VIBE_TOOL_GROUP}.{SET_PR_AUTO_MERGE_TOOL_NAME}": SET_PR_AUTO_MERGE_TOOL_NAME,
    f"{VIBE_TOOL_GROUP}.{ATTACH_PULL_REQUEST_TOOL_NAME}": ATTACH_PULL_REQUEST_TOOL_NAME,
    f"{VIBE_TOOL_GROUP}.{DETACH_PULL_REQUEST_TOOL_NAME}": DETACH_PULL_REQUEST_TOOL_NAME,
    f"{VIBE_TOOL_GROUP}.{WEB_FETCH_TOOL_NAME}": WEB_FETCH_TOOL_NAME,
    f"{VIBE_TOOL_GROUP}.{WEB_SEARCH_TOOL_NAME}": WEB_SEARCH_TOOL_NAME,
}

# "ask" routes through Vibe's permission resolver. Cron and web_search default to
# allowed there, while explicit config and session permission overrides still take
# precedence (and configured "ask" prompts the user directly rather than going
# through Smart Approve).
# Archiving or restoring sessions keeps the resolver's default: ask. Listing,
# reading, marking sessions seen, renaming and pinning sessions default to
# allowed there.
# Starting and messaging sessions are not pinned: they take the session
# policy's mode: the classifier under smart approve, a prompt under the default
# policy, and allow under auto-approve.
# Scratchpad writes only inside the session's own storage and is pinned allowed.
VIBE_PROVIDED_TOOL_MODES: dict[str, ToolApprovalMode] = {
    TODO_TOOL_NAME: "ask",
    CRON_TOOL_NAME: "ask",
    WEB_SEARCH_TOOL_NAME: "ask",
    LIST_SESSIONS_TOOL_NAME: "ask",
    READ_SESSION_TOOL_NAME: "ask",
    RENAME_SESSION_TOOL_NAME: "ask",
    # Sends nothing itself: it only marks the reply the turn already owes.
    REQUEST_ANSWER_TOOL_NAME: "allow",
    ARCHIVE_SESSIONS_TOOL_NAME: "ask",
    RESTORE_SESSIONS_TOOL_NAME: "ask",
    MARK_SESSIONS_SEEN_TOOL_NAME: "ask",
    PIN_SESSIONS_TOOL_NAME: "ask",
    SCRATCHPAD_TOOL_NAME: "allow",
    # The goal tools touch only the session's own goal, and the user keeps every
    # lifecycle control, so they never ask.
    **dict.fromkeys(GOAL_TOOL_NAMES, "allow"),
    # Moving off the user's checkout is the safe direction: never asked about.
    ENTER_WORKTREE_TOOL_NAME: "allow",
    # Only records that the session compacts once its turn ends, as the user's
    # own `/compact` would; the tool's description limits it to a user's ask.
    COMPACT_CONTEXT_TOOL_NAME: "allow",
    # Listing defaults to allowed in the resolver; a move asks unless its folder is trusted.
    LIST_PROJECTS_TOOL_NAME: "ask",
    MOVE_TO_PROJECT_TOOL_NAME: "ask",
    # The session would push to the pull request on its own: the resolver asks
    # every time and remembers no answer.
    SET_PR_AUTO_FIX_TOOL_NAME: "ask",
    # Changes only this session's own switch: allowed by default in the
    # resolver, so a configured "ask" or "never" still applies.
    SET_PR_ARCHIVE_ON_MERGE_TOOL_NAME: "ask",
    # The resolver asks on a pull request someone else opened, every time, and
    # remembers no answer.
    SET_PR_AUTO_MERGE_TOOL_NAME: "ask",
    ATTACH_PULL_REQUEST_TOOL_NAME: "ask",
    DETACH_PULL_REQUEST_TOOL_NAME: "ask",
    # Local web_fetch makes outbound requests from the user's machine/network:
    # always gated by Vibe's URL_PATTERN resolver, never by Smart Approve.
    WEB_FETCH_TOOL_NAME: "ask",
}

# Provided tools explicitly excluded from Smart Approve on the Session API path.
# Kept narrowly scoped so other vibe.* tools continue using Smart Approve normally.
VIBE_SMART_APPROVE_EXCLUDED_MODES: dict[str, ToolApprovalMode] = {
    WEB_FETCH_TOOL_NAME: "ask",
    WEB_SEARCH_TOOL_NAME: "ask",
}


def vibe_tool_groups(  # noqa: PLR0913 - independent optional client capabilities
    available_tools: Container[str],
    *,
    enabled_tools: Sequence[str] = (),
    disabled_tools: Sequence[str] = (),
    session_spawn: Sequence[SpawnModel] | None = None,
    session_peers: bool = False,
    session_peer_restore: bool = False,
    session_peer_rename: bool = False,
    goals: bool = False,
    session_peer_mark_seen: bool = False,
    session_peer_pin: bool = False,
    enter_worktree: bool = False,
    compact_context: bool = False,
    projects: bool = False,
    pull_request_tools: bool = False,
    pull_request_list_tools: bool = False,
    cron: bool = True,
    web_fetch: bool = False,
    web_search: bool = False,
) -> list[RustToolGroupDefinition]:
    # Todo follows the legacy roster, so a tool switched off in config stays off here
    # too. The scratchpad has no catalogue entry to be filtered out of, so it reads
    # the same globs itself rather than escaping tool filtering entirely.
    tools: list[RustProvidedToolDefinition] = []
    if TODO_TOOL_NAME in available_tools:
        tools.append(
            RustProvidedToolDefinition(
                name=TODO_TOOL_NAME,
                description=Todo.get_full_description(),
                input_schema=TodoArgs.model_json_schema(),
                output_schema=TodoResult.model_json_schema(),
                # Programmatic too: a `run_typescript` program is one tool call, so a
                # direct-only tool leaves the list frozen until the program returns.
                exposure="direct_and_programmatic",
            )
        )
    if _passes_tool_filters(
        SCRATCHPAD_TOOL_NAME, enabled=enabled_tools, disabled=disabled_tools
    ):
        tools.append(
            RustProvidedToolDefinition(
                name=SCRATCHPAD_TOOL_NAME,
                description=SCRATCHPAD_TOOL_DESCRIPTION,
                input_schema=ScratchpadArgs.model_json_schema(),
                output_schema=ScratchpadResult.model_json_schema(),
                exposure="direct",
            )
        )
    if cron and _passes_tool_filters(
        CRON_TOOL_NAME, enabled=enabled_tools, disabled=disabled_tools
    ):
        tools.append(
            RustProvidedToolDefinition(
                name=CRON_TOOL_NAME,
                description=CRON_TOOL_DESCRIPTION,
                input_schema=cron_input_schema(),
                output_schema=CronResult.model_json_schema(),
                exposure="direct",
            )
        )
    tools.extend(
        _web_fetch_tools(
            offered=web_fetch,
            available_tools=available_tools,
            enabled_tools=enabled_tools,
            disabled_tools=disabled_tools,
        )
    )
    tools.extend(
        _web_search_tools(
            offered=web_search,
            enabled_tools=enabled_tools,
            disabled_tools=disabled_tools,
        )
    )
    if session_spawn is not None and start_session_offered(
        enabled_tools=enabled_tools, disabled_tools=disabled_tools
    ):
        tools.append(
            RustProvidedToolDefinition(
                name=START_SESSION_TOOL_NAME,
                description=START_SESSION_TOOL_DESCRIPTION,
                input_schema=start_session_input_schema(session_spawn),
                output_schema=StartSessionResult.model_json_schema(),
                exposure="direct",
            )
        )
    if enter_worktree and enter_worktree_offered(
        enabled_tools=enabled_tools, disabled_tools=disabled_tools
    ):
        tools.append(
            RustProvidedToolDefinition(
                name=ENTER_WORKTREE_TOOL_NAME,
                description=ENTER_WORKTREE_TOOL_DESCRIPTION,
                input_schema=EnterWorktreeArgs.model_json_schema(),
                output_schema=EnterWorktreeResult.model_json_schema(),
                exposure="direct",
            )
        )
    tools.extend(
        _compact_context_tools(
            offered=compact_context,
            enabled_tools=enabled_tools,
            disabled_tools=disabled_tools,
        )
    )
    if projects:
        tools.extend(
            _project_tools(enabled_tools=enabled_tools, disabled_tools=disabled_tools)
        )
    tools.extend(
        _pull_request_tools(
            automations=pull_request_tools,
            pull_request_list=pull_request_list_tools,
            enabled_tools=enabled_tools,
            disabled_tools=disabled_tools,
        )
    )
    if session_peers:
        for name, description, args, result in (
            (
                LIST_SESSIONS_TOOL_NAME,
                LIST_SESSIONS_TOOL_DESCRIPTION,
                ListSessionsArgs,
                SessionPeerListResponse,
            ),
            (
                READ_SESSION_TOOL_NAME,
                READ_SESSION_TOOL_DESCRIPTION,
                ReadSessionArgs,
                SessionPeerReadResponse,
            ),
            (
                SEND_TO_SESSION_TOOL_NAME,
                SEND_TO_SESSION_TOOL_DESCRIPTION,
                SendToSessionArgs,
                SessionPeerSendResponse,
            ),
            (
                REQUEST_ANSWER_TOOL_NAME,
                REQUEST_ANSWER_TOOL_DESCRIPTION,
                RequestAnswerArgs,
                RequestAnswerResult,
            ),
            (
                ARCHIVE_SESSIONS_TOOL_NAME,
                ARCHIVE_SESSIONS_TOOL_DESCRIPTION,
                ArchiveSessionsArgs,
                ArchiveSessionsResult,
            ),
            (
                RESTORE_SESSIONS_TOOL_NAME,
                RESTORE_SESSIONS_TOOL_DESCRIPTION,
                RestoreSessionsArgs,
                SessionPeerRestoreResponse,
            ),
            (
                RENAME_SESSION_TOOL_NAME,
                RENAME_SESSION_TOOL_DESCRIPTION,
                RenameSessionArgs,
                SessionPeerRenameResponse,
            ),
            (
                MARK_SESSIONS_SEEN_TOOL_NAME,
                MARK_SESSIONS_SEEN_TOOL_DESCRIPTION,
                MarkSessionsSeenArgs,
                SessionPeerMarkSeenResponse,
            ),
            (
                PIN_SESSIONS_TOOL_NAME,
                PIN_SESSIONS_TOOL_DESCRIPTION,
                PinSessionsArgs,
                SessionPeerPinResponse,
            ),
        ):
            if not {
                RENAME_SESSION_TOOL_NAME: session_peer_rename,
                RESTORE_SESSIONS_TOOL_NAME: session_peer_restore,
                MARK_SESSIONS_SEEN_TOOL_NAME: session_peer_mark_seen,
                PIN_SESSIONS_TOOL_NAME: session_peer_pin,
            }.get(name, True):
                continue
            if _passes_tool_filters(
                name, enabled=enabled_tools, disabled=disabled_tools
            ):
                tools.append(
                    RustProvidedToolDefinition(
                        name=name,
                        description=description,
                        input_schema=args.model_json_schema(),
                        output_schema=result.model_json_schema(by_alias=False),
                        # A program can filter sessions on any field; what acts
                        # on them stays a direct call, honoring per-tool policy.
                        exposure="direct_and_programmatic"
                        if name in _PEER_READ_TOOL_NAMES
                        else "direct",
                    )
                )
    if goals:
        for name, description, args in (
            (GET_GOAL_TOOL_NAME, GET_GOAL_TOOL_DESCRIPTION, GetGoalArgs),
            (CREATE_GOAL_TOOL_NAME, CREATE_GOAL_TOOL_DESCRIPTION, CreateGoalArgs),
            (UPDATE_GOAL_TOOL_NAME, UPDATE_GOAL_TOOL_DESCRIPTION, UpdateGoalArgs),
        ):
            if not _passes_tool_filters(
                name, enabled=enabled_tools, disabled=disabled_tools
            ):
                continue
            tools.append(
                RustProvidedToolDefinition(
                    name=name,
                    description=description,
                    input_schema=args.model_json_schema(),
                    output_schema=GoalToolResult.model_json_schema(by_alias=False),
                    exposure="direct",
                )
            )
    if not tools:
        return []

    return [
        RustToolGroupDefinition(
            name=VIBE_TOOL_GROUP, description="Vibe's own tools.", tools=tools
        )
    ]


LEGACY_WEB_SEARCH_TOOL_NAME = "connector_web_search_web_search"
LEGACY_WEB_SEARCH_ROUTE_NAME = "connector_web_search.web_search"
_WEB_SEARCH_FILTER_NAMES = (
    WEB_SEARCH_TOOL_NAME,
    LEGACY_WEB_SEARCH_TOOL_NAME,
    LEGACY_WEB_SEARCH_ROUTE_NAME,
)


def web_search_disabled_by_connector_config(config: VibeConfigSchema) -> bool:
    """Whether ``[[connectors]]`` opts out of the legacy ``web_search`` tool."""
    return any(
        connector.name == WEB_SEARCH_TOOL_NAME
        and (connector.disabled or WEB_SEARCH_TOOL_NAME in connector.disabled_tools)
        for connector in config.connectors
    )


def _configured_permission(entry: object) -> ToolPermission | None:
    if not isinstance(entry, Mapping):
        return None
    raw = entry.get("permission")
    if isinstance(raw, ToolPermission):
        return raw
    if isinstance(raw, str):
        try:
            return ToolPermission(raw.lower())
        except ValueError:
            return None
    return None


def has_explicit_web_search_permission(config: VibeConfigSchema) -> bool:
    """Whether ``[tools.web_search]`` explicitly sets a ``permission``."""
    return _configured_permission(config.tools.get(WEB_SEARCH_TOOL_NAME)) is not None


def has_explicit_web_search_config(config: VibeConfigSchema) -> bool:
    """Whether ``[tools.web_search]`` explicitly opts in via ``permission`` or ``model``."""
    entry = config.tools.get(WEB_SEARCH_TOOL_NAME)
    if not isinstance(entry, Mapping):
        return False
    if _configured_permission(entry) is not None:
        return True
    model = entry.get("model")
    return isinstance(model, str) and bool(model.strip())


def effective_web_search_permission(
    config: VibeConfigSchema, *, session_permission: ToolPermission | None = None
) -> ToolPermission:
    """Effective permission for ``vibe.web_search``, carrying over legacy opt-outs.

    Honors ``enable_connectors = false``, ``[[connectors]]`` opt-outs for
    ``web_search``, and ``[tools.connector_web_search_web_search].permission``
    so users and orgs that previously restricted or disabled connector web
    search keep that policy, without failing when unrelated fields (such as
    ``model`` or ``timeout``) are invalid. An explicit
    ``[tools.web_search].permission`` takes precedence over
    ``enable_connectors = false`` and ``[[connectors]]`` opt-outs (which also
    control ``open_url`` in ``/mcp``), while a legacy ``permission = "never"``
    always denies.
    """
    primary_permission = _configured_permission(config.tools.get(WEB_SEARCH_TOOL_NAME))
    legacy_permission = _configured_permission(
        config.tools.get(LEGACY_WEB_SEARCH_TOOL_NAME)
    )
    if (
        legacy_permission is ToolPermission.NEVER
        or primary_permission is ToolPermission.NEVER
    ):
        return ToolPermission.NEVER

    if primary_permission is None and (
        not config.enable_connectors or web_search_disabled_by_connector_config(config)
    ):
        return ToolPermission.NEVER

    if session_permission is not None:
        return session_permission

    if primary_permission is not None:
        return primary_permission

    if legacy_permission is not None:
        return legacy_permission

    return ToolPermission.ALWAYS


def _web_search_passes_filters(
    *, enabled_tools: Sequence[str], disabled_tools: Sequence[str]
) -> bool:
    if enabled_tools and not any(
        name_matches(candidate, list(enabled_tools))
        for candidate in _WEB_SEARCH_FILTER_NAMES
    ):
        return False
    return not (
        disabled_tools
        and any(
            name_matches(candidate, list(disabled_tools))
            for candidate in _WEB_SEARCH_FILTER_NAMES
        )
    )


def _web_search_tools(
    *, offered: bool, enabled_tools: Sequence[str], disabled_tools: Sequence[str]
) -> list[RustProvidedToolDefinition]:
    if not offered or not _web_search_passes_filters(
        enabled_tools=enabled_tools, disabled_tools=disabled_tools
    ):
        return []
    return [
        RustProvidedToolDefinition(
            name=WEB_SEARCH_TOOL_NAME,
            description=web_search_tool_description(),
            input_schema=WebSearchArgs.model_json_schema(),
            output_schema=WebSearchResult.model_json_schema(),
            exposure="direct",
        )
    ]


def _project_tools(
    *, enabled_tools: Sequence[str], disabled_tools: Sequence[str]
) -> list[RustProvidedToolDefinition]:
    return [
        RustProvidedToolDefinition(
            name=name,
            description=description,
            input_schema=args.model_json_schema(),
            output_schema=result.model_json_schema(),
            exposure="direct",
        )
        for name, description, args, result in (
            (
                LIST_PROJECTS_TOOL_NAME,
                LIST_PROJECTS_TOOL_DESCRIPTION,
                ListProjectsArgs,
                ListProjectsResult,
            ),
            (
                MOVE_TO_PROJECT_TOOL_NAME,
                MOVE_TO_PROJECT_TOOL_DESCRIPTION,
                MoveToProjectArgs,
                MoveToProjectResult,
            ),
        )
        if _passes_tool_filters(name, enabled=enabled_tools, disabled=disabled_tools)
    ]


def _web_fetch_tools(
    *,
    offered: bool,
    available_tools: Container[str],
    enabled_tools: Sequence[str],
    disabled_tools: Sequence[str],
) -> list[RustProvidedToolDefinition]:
    if (
        not offered
        or WEB_FETCH_TOOL_NAME not in available_tools
        or not _passes_tool_filters(
            WEB_FETCH_TOOL_NAME, enabled=enabled_tools, disabled=disabled_tools
        )
    ):
        return []
    return [
        RustProvidedToolDefinition(
            name=WEB_FETCH_TOOL_NAME,
            description=WEB_FETCH_TOOL_DESCRIPTION,
            input_schema=WebFetchArgs.model_json_schema(),
            output_schema=WebFetchResult.model_json_schema(),
            exposure="direct",
        )
    ]


def _pull_request_tools(
    *,
    automations: bool,
    pull_request_list: bool,
    enabled_tools: Sequence[str],
    disabled_tools: Sequence[str],
) -> list[RustProvidedToolDefinition]:
    offered: list[tuple[str, str, type[BaseModel], type[BaseModel]]] = []
    if automations:
        offered += [
            (
                SET_PR_AUTO_FIX_TOOL_NAME,
                SET_PR_AUTO_FIX_TOOL_DESCRIPTION,
                SetPrAutoFixArgs,
                SetPrAutoFixResult,
            ),
            (
                SET_PR_ARCHIVE_ON_MERGE_TOOL_NAME,
                SET_PR_ARCHIVE_ON_MERGE_TOOL_DESCRIPTION,
                SetPrArchiveOnMergeArgs,
                SetPrArchiveOnMergeResult,
            ),
            (
                SET_PR_AUTO_MERGE_TOOL_NAME,
                SET_PR_AUTO_MERGE_TOOL_DESCRIPTION,
                SetPrAutoMergeArgs,
                SetPrAutoMergeResult,
            ),
        ]
    if pull_request_list:
        offered += [
            (
                ATTACH_PULL_REQUEST_TOOL_NAME,
                ATTACH_PULL_REQUEST_TOOL_DESCRIPTION,
                AttachPullRequestArgs,
                AttachPullRequestResult,
            ),
            (
                DETACH_PULL_REQUEST_TOOL_NAME,
                DETACH_PULL_REQUEST_TOOL_DESCRIPTION,
                DetachPullRequestArgs,
                DetachPullRequestResult,
            ),
        ]
    return [
        RustProvidedToolDefinition(
            name=name,
            description=description,
            input_schema=args.model_json_schema(),
            output_schema=result.model_json_schema(),
            exposure="direct",
        )
        for name, description, args, result in offered
        if _passes_tool_filters(name, enabled=enabled_tools, disabled=disabled_tools)
    ]


def _compact_context_tools(
    *, offered: bool, enabled_tools: Sequence[str], disabled_tools: Sequence[str]
) -> list[RustProvidedToolDefinition]:
    if not offered or not _passes_tool_filters(
        COMPACT_CONTEXT_TOOL_NAME, enabled=enabled_tools, disabled=disabled_tools
    ):
        return []
    return [
        RustProvidedToolDefinition(
            name=COMPACT_CONTEXT_TOOL_NAME,
            description=COMPACT_CONTEXT_TOOL_DESCRIPTION,
            input_schema=CompactContextArgs.model_json_schema(),
            output_schema=CompactContextResult.model_json_schema(),
            exposure="direct",
        )
    ]


def enter_worktree_offered(
    *, enabled_tools: Sequence[str], disabled_tools: Sequence[str]
) -> bool:
    return _passes_tool_filters(
        ENTER_WORKTREE_TOOL_NAME, enabled=enabled_tools, disabled=disabled_tools
    )


def start_session_offered(
    *, enabled_tools: Sequence[str], disabled_tools: Sequence[str]
) -> bool:
    return _passes_tool_filters(
        START_SESSION_TOOL_NAME, enabled=enabled_tools, disabled=disabled_tools
    )


def _passes_tool_filters(
    name: str, *, enabled: Sequence[str], disabled: Sequence[str]
) -> bool:
    if enabled and not name_matches(name, list(enabled)):
        return False
    return not (disabled and name_matches(name, list(disabled)))


class VibeProvidedTools:
    def __init__(self) -> None:
        # Held here rather than in the executor closure so a rewind can drop it: an
        # in-place rewind keeps the session alive, and a list that outlived the
        # truncated history would let `todo read` return the discarded entries.
        self._todos: dict[str, list[TodoItem]] = {}

    def runner_factory(  # noqa: PLR0913 - one optional hook per tool family, all keyword-only
        self,
        storage_root: str | Path,
        *,
        max_todos: Callable[[], int],
        scheduled_loops: Callable[[str], Awaitable[UnifiedScheduledLoops]]
        | None = None,
        session_spawner: SessionSpawner | None = None,
        session_origin: SessionOriginResolver | None = None,
        session_peers: SessionPeers | None = None,
        session_hosts: SessionHosts,
        hops_of: HopsOf | None = None,
        pace_hops: PaceHops | None = None,
        goals: Callable[[str], GoalController] | None = None,
        sender_of: SenderOf | None = None,
        starter_of: StarterOf | None = None,
        started_sessions: StartedSessions | None = None,
        owes_reply_to: TurnOwesReplyTo | None = None,
        request_answer: TurnRequestAnswer | None = None,
        archive_when_turn_ends: ArchiveWhenTurnEnds | None = None,
        turn_starts: TurnStarts | None = None,
        enter_worktree: WorktreeEnterer | None = None,
        compact_context: ContextCompactionParker | None = None,
        list_projects: ProjectLister | None = None,
        move_to_project: ProjectMover | None = None,
        loop_anchor_of: Callable[[str], str | None] | None = None,
        cron_finished: Callable[[str, str, ToolOutcome], None] | None = None,
        set_pr_auto_fix: PrAutoFixSetter | None = None,
        set_pr_archive_on_merge: PrArchiveOnMergeSetter | None = None,
        set_pr_auto_merge: PrAutoMergeSetter | None = None,
        attach_pull_request: PullRequestAttacher | None = None,
        detach_pull_request: PullRequestDetacher | None = None,
        web_fetch_config: Callable[[], WebFetchConfig] | None = None,
        web_search: WebSearchExecutor | None = None,
    ) -> ToolRunnerFactory:
        """Build the runner of Vibe's own tools for one Session."""
        root = Path(storage_root).expanduser().resolve()
        pull_request_tools: dict[
            str, tuple[_PullRequestHook | None, type[BaseModel]]
        ] = {
            SET_PR_AUTO_FIX_TOOL_NAME: (set_pr_auto_fix, SetPrAutoFixArgs),
            SET_PR_ARCHIVE_ON_MERGE_TOOL_NAME: (
                set_pr_archive_on_merge,
                SetPrArchiveOnMergeArgs,
            ),
            SET_PR_AUTO_MERGE_TOOL_NAME: (set_pr_auto_merge, SetPrAutoMergeArgs),
            ATTACH_PULL_REQUEST_TOOL_NAME: (attach_pull_request, AttachPullRequestArgs),
            DETACH_PULL_REQUEST_TOOL_NAME: (detach_pull_request, DetachPullRequestArgs),
        }

        def build(session_id: str) -> ToolRunner:
            todos = self._todos.setdefault(session_id, [])
            directory = scratchpad_dir(root, session_id)

            async def run(call: ToolCall) -> ToolOutcome:  # noqa: PLR0912 - one branch per tool family
                try:
                    if call.tool == CRON_TOOL_NAME:
                        if scheduled_loops is None:
                            raise ValueError(
                                "Scheduled prompts are not available for this session"
                            )
                        result = await run_cron(
                            CronArgs.model_validate(call.arguments),
                            scheduled_loops=await scheduled_loops(session_id),
                            request_anchor=(
                                loop_anchor_of(session_id)
                                if loop_anchor_of is not None
                                else None
                            ),
                        )
                    elif call.tool == START_SESSION_TOOL_NAME:
                        if session_spawner is None or session_origin is None:
                            raise ValueError(
                                "Starting sessions is not available for this session"
                            )
                        result = await run_start_session(
                            StartSessionArgs.model_validate(call.arguments),
                            parent_session_id=session_id,
                            invocation_id=call.invocation_id,
                            origin_of=session_origin,
                            spawner=session_spawner,
                        )
                    elif call.tool in GOAL_TOOL_NAMES:
                        if goals is None:
                            raise ValueError("Goals are not available for this session")
                        result = await goals(session_id).run_tool(
                            call.tool,
                            call.arguments,
                            call_id=call.invocation_id,
                            turn_id=call.turn_id,
                        )
                    elif call.tool == ENTER_WORKTREE_TOOL_NAME:
                        if enter_worktree is None:
                            raise ValueError(
                                "Worktrees are not available for this session"
                            )
                        result = await run_enter_worktree(
                            EnterWorktreeArgs.model_validate(call.arguments),
                            session_id=session_id,
                            enter=enter_worktree,
                        )
                    elif call.tool == COMPACT_CONTEXT_TOOL_NAME:
                        if compact_context is None:
                            raise ValueError(
                                "Compacting the context is not available for this "
                                "session"
                            )
                        result = run_compact_context(
                            CompactContextArgs.model_validate(call.arguments),
                            session_id=session_id,
                            park=compact_context,
                        )
                    elif call.tool == WEB_FETCH_TOOL_NAME:
                        result = await run_web_fetch(
                            WebFetchArgs.model_validate(call.arguments),
                            config=(
                                web_fetch_config()
                                if web_fetch_config is not None
                                else WebFetchConfig()
                            ),
                        )
                    elif hook := pull_request_tools.get(call.tool):
                        result = await _run_pull_request_tool(call, session_id, *hook)
                    elif call.tool in PROJECT_TOOL_NAMES:
                        result = await _run_project_tool(
                            call,
                            session_id,
                            list_projects=list_projects,
                            move_to_project=move_to_project,
                        )
                    elif peer_tool := _PEER_TOOLS.get(call.tool):
                        if session_peers is None or hops_of is None:
                            raise ValueError(
                                "Other sessions are not reachable from this session"
                            )
                        result = await peer_tool(
                            call,
                            session_id,
                            session_peers,
                            PeerContext(
                                hops_of=hops_of,
                                pace_hops=pace_hops,
                                hosts=session_hosts,
                                sender_of=sender_of,
                                starter_of=starter_of,
                                started_sessions=started_sessions,
                                owes_reply_to=None
                                if owes_reply_to is None
                                else partial(_for_turn, owes_reply_to, call.turn_id),
                                request_answer=None
                                if request_answer is None
                                else partial(
                                    _asking_in_turn, request_answer, call.turn_id
                                ),
                                archive_when_turn_ends=archive_when_turn_ends,
                                **(
                                    {}
                                    if turn_starts is None
                                    else {"turn_starts": turn_starts}
                                ),
                            ),
                        )
                    else:
                        result = await _run(
                            call,
                            session_id=session_id,
                            todos=todos,
                            directory=directory,
                            max_todos=max_todos(),
                            web_search=web_search,
                        )
                # A rejected call reaches the model as a correctable tool failure
                # rather than killing the turn.
                except (
                    ValidationError,
                    ValueError,
                    OSError,
                    LoopError,
                    ScheduledLoopStoreError,
                    SessionSpawnError,
                    SessionPeerError,
                    GoalError,
                    GoalStoreError,
                    EnterWorktreeError,
                    CompactContextError,
                    ProjectMoveError,
                    PullRequestToolError,
                    WebFetchError,
                    WebSearchError,
                ) as error:
                    if isinstance(error, SessionPeerError):
                        log_timeout(error, tool=call.tool, session_id=session_id)
                    return _failed(error)
                return _succeeded(result)

            async def execute(call: ToolCall) -> ToolOutcome:
                outcome = await run(call)
                if call.tool == CRON_TOOL_NAME and cron_finished is not None:
                    try:
                        cron_finished(
                            session_id, cron_operation(call.arguments), outcome
                        )
                    except Exception:
                        logger.warning(
                            "Failed to send schedule telemetry", exc_info=True
                        )
                return outcome

            return execute

        return build

    def forget_todos(self, session_id: str) -> None:
        # In place, because the session's executor closure holds this same list.
        self._todos.get(session_id, []).clear()

    def adopt(self, other: VibeProvidedTools) -> None:
        # By reference: a live session's executor closes over the lists the previous
        # holder handed out, so a copy would leave them unreachable.
        self._todos = other._todos


async def _run(
    call: ToolCall,
    *,
    session_id: str,
    todos: list[TodoItem],
    directory: Path,
    max_todos: int,
    web_search: WebSearchExecutor | None = None,
) -> BaseModel:
    if call.tool == TODO_TOOL_NAME:
        return _run_todo(call.arguments, todos, max_todos=max_todos)
    if call.tool == SCRATCHPAD_TOOL_NAME:
        args = ScratchpadArgs.model_validate(call.arguments)
        return await asyncio.to_thread(run_scratchpad, args, directory=directory)
    if call.tool == WEB_SEARCH_TOOL_NAME:
        if web_search is None:
            raise ValueError("Web search is not available for this session")
        return await web_search(
            WebSearchArgs.model_validate(call.arguments), session_id=session_id
        )
    raise ValueError(f"Unsupported {VIBE_TOOL_GROUP} tool: {call.tool}")


type _PullRequestHook = Callable[[str, Any], Awaitable[BaseModel]]


async def _run_pull_request_tool(
    call: ToolCall,
    session_id: str,
    hook: _PullRequestHook | None,
    args: type[BaseModel],
) -> BaseModel:
    if hook is None:
        raise ValueError(f"{call.tool} is not available for this session")
    return await hook(session_id, args.model_validate(call.arguments))


async def _run_project_tool(
    call: ToolCall,
    session_id: str,
    *,
    list_projects: ProjectLister | None,
    move_to_project: ProjectMover | None,
) -> BaseModel:
    if list_projects is None or move_to_project is None:
        raise ValueError("Projects are not available for this session")
    if call.tool == LIST_PROJECTS_TOOL_NAME:
        ListProjectsArgs.model_validate(call.arguments)
        return await list_projects(session_id)
    return await move_to_project(
        session_id, MoveToProjectArgs.model_validate(call.arguments)
    )


type _PeerToolRunner = Callable[
    [ToolCall, str, SessionPeers, PeerContext], Awaitable[BaseModel]
]

_PEER_TOOLS: dict[str, _PeerToolRunner] = {
    LIST_SESSIONS_TOOL_NAME: lambda call, session_id, peers, peer: run_list_sessions(
        ListSessionsArgs.model_validate(call.arguments),
        session_id=session_id,
        peers=peers,
        peer=peer,
    ),
    READ_SESSION_TOOL_NAME: lambda call, session_id, peers, _peer: run_read_session(
        ReadSessionArgs.model_validate(call.arguments),
        session_id=session_id,
        peers=peers,
    ),
    SEND_TO_SESSION_TOOL_NAME: lambda call, session_id, peers, peer: (
        run_send_to_session(
            SendToSessionArgs.model_validate(call.arguments),
            session_id=session_id,
            invocation_id=call.invocation_id,
            peers=peers,
            peer=peer,
        )
    ),
    REQUEST_ANSWER_TOOL_NAME: lambda call, session_id, peers, peer: run_request_answer(
        RequestAnswerArgs.model_validate(call.arguments),
        session_id=session_id,
        peers=peers,
        peer=peer,
    ),
    ARCHIVE_SESSIONS_TOOL_NAME: lambda call, session_id, peers, peer: (
        run_archive_sessions(
            ArchiveSessionsArgs.model_validate(call.arguments),
            session_id=session_id,
            peers=peers,
            peer=peer,
        )
    ),
    RESTORE_SESSIONS_TOOL_NAME: lambda call, session_id, peers, _peer: (
        run_restore_sessions(
            RestoreSessionsArgs.model_validate(call.arguments),
            session_id=session_id,
            peers=peers,
        )
    ),
    RENAME_SESSION_TOOL_NAME: lambda call, session_id, peers, peer: run_rename_session(
        RenameSessionArgs.model_validate(call.arguments),
        session_id=session_id,
        peers=peers,
        sender_of=peer.sender_of,
    ),
    MARK_SESSIONS_SEEN_TOOL_NAME: lambda call, session_id, peers, _peer: (
        run_mark_sessions_seen(
            MarkSessionsSeenArgs.model_validate(call.arguments),
            session_id=session_id,
            peers=peers,
        )
    ),
    PIN_SESSIONS_TOOL_NAME: lambda call, session_id, peers, peer: run_pin_sessions(
        PinSessionsArgs.model_validate(call.arguments),
        session_id=session_id,
        peers=peers,
        sender_of=peer.sender_of,
    ),
}
_PEER_READ_TOOL_NAMES = frozenset({LIST_SESSIONS_TOOL_NAME, READ_SESSION_TOOL_NAME})


def _run_todo(
    arguments: object, todos: list[TodoItem], *, max_todos: int
) -> TodoResult:
    args = TodoArgs.model_validate(arguments)
    if args.action == "read":
        return read_todos(todos)

    result = write_todos(args.todos or [], max_todos=max_todos)
    todos[:] = result.todos
    return result


def resolved_max_todos(overrides: Mapping[str, Any] | None) -> int:
    """``[tools.todo].max_todos``, validated by the legacy tool's own config model."""
    try:
        return TodoConfig.model_validate(dict(overrides or {})).max_todos
    except ValidationError:
        return TodoConfig().max_todos


def _succeeded(result: BaseModel) -> ToolSucceeded:
    # Snake case, like the arguments the model passes back.
    payload = result.model_dump(mode="json", by_alias=False)
    if isinstance(result, WebSearchResult):
        # Model reads ``text`` wrapped in <untrusted_web_content>; UI readers
        # consume ``output`` (structured_content) without raw wrapper tags.
        return ToolSucceeded(text=format_web_search_model_text(result), output=payload)
    return ToolSucceeded(text=json.dumps(payload, ensure_ascii=False), output=payload)


def _failed(error: Exception) -> ToolFailed:
    reason = (
        error.reason
        if isinstance(error, SessionSpawnError | SessionPeerError)
        else None
    )
    details: dict[str, JsonValue] | None = (
        None if reason is None else {"reason": reason}
    )
    if details is not None and isinstance(error, SessionPeerError):
        if error.process_id is not None:
            details["process_id"] = error.process_id
    return ToolFailed(code="tool_failed", message=str(error), details=details)


__all__ = [
    "LEGACY_WEB_SEARCH_ROUTE_NAME",
    "LEGACY_WEB_SEARCH_TOOL_NAME",
    "TODO_TOOL_NAME",
    "USER_QUESTION",
    "USER_QUESTION_GROUP",
    "VIBE_PROVIDED_TOOL_MODES",
    "VIBE_PROVIDED_TOOL_NAMES",
    "VIBE_SMART_APPROVE_EXCLUDED_MODES",
    "VIBE_TOOL_GROUP",
    "WEB_FETCH_TOOL_NAME",
    "WEB_SEARCH_TOOL_NAME",
    "VibeProvidedTools",
    "effective_web_search_permission",
    "has_explicit_web_search_config",
    "has_explicit_web_search_permission",
    "resolved_max_todos",
    "resolved_web_fetch_config",
    "vibe_tool_groups",
    "web_search_disabled_by_connector_config",
]


def _for_turn(
    owes_reply_to: TurnOwesReplyTo, turn_id: str, session_id: str
) -> frozenset[str]:
    return owes_reply_to(session_id, turn_id)


async def _asking_in_turn(
    request_answer: TurnRequestAnswer,
    turn_id: str,
    session_id: str,
    to_session_id: str | None,
    question: str,
) -> str:
    return await request_answer(session_id, turn_id, to_session_id, question)
