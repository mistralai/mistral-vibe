from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal, cast
from urllib.error import URLError

import jsonschema
from pydantic import BaseModel, Field, JsonValue
import pytest

from mistralai_vibe_local_harness.protocol import (
    JsonObject,
    JsonSchema,
    RustEvent,
    RustProtocolError,
    RustProvidedToolCall,
    RustProvidedToolCallAction,
    RustTextContentBlock,
    RustToolFailedEvent,
    RustToolFailureResult,
    RustToolGroupDefinition,
    RustToolSucceededEvent,
)
from mistralai_vibe_local_harness.vibe import (
    LocalRuntimeAdapterConfig,
    StaticProviderCredentials,
)
from mistralai_vibe_local_harness.vibe._local_actions import (
    ApprovalGrant,
    build_local_action_executor,
)
from mistralai_vibe_local_harness.vibe._smart_approve import (
    ClassificationTier,
    ClassificationVerdict,
    RiskClassificationRequest,
    RiskClassificationResult,
)
from tests.app_server._hop_time import FakeHopTime
from tests.conftest import build_test_vibe_config
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from vibe.app_server._cron import (
    CRON_TOOL_NAME,
    CronArgs,
    CronLoop,
    action_input_schema,
    cron_input_schema,
    cron_operation,
)
from vibe.app_server._loop_schedule import ScheduledLoopSchedule
from vibe.app_server._pr_archive_on_merge import (
    SET_PR_ARCHIVE_ON_MERGE_TOOL_NAME,
    SetPrArchiveOnMergeArgs,
    SetPrArchiveOnMergeResult,
)
from vibe.app_server._pr_attach import (
    ATTACH_PULL_REQUEST_TOOL_NAME,
    DETACH_PULL_REQUEST_TOOL_NAME,
    AttachPullRequestArgs,
    AttachPullRequestResult,
    DetachPullRequestArgs,
    DetachPullRequestResult,
    pull_request_list_tools_offered,
)
from vibe.app_server._pr_auto_fix import (
    SET_PR_AUTO_FIX_TOOL_NAME,
    PullRequestToolError,
    SetPrAutoFixArgs,
    SetPrAutoFixResult,
)
from vibe.app_server._pr_auto_merge import (
    SET_PR_AUTO_MERGE_TOOL_NAME,
    SetPrAutoMergeArgs,
    SetPrAutoMergeResult,
)
from vibe.app_server._provided_tool_executor import provided_tool_executor_factory
from vibe.app_server._provided_tools import (
    TODO_TOOL_NAME,
    VIBE_PROVIDED_TOOL_MODES,
    VIBE_PROVIDED_TOOL_NAMES,
    VIBE_TOOL_GROUP,
    VibeProvidedTools,
    resolved_max_todos,
    vibe_tool_groups,
)
from vibe.app_server._session_hosts import NO_SESSION_HOSTS
from vibe.app_server._session_spawn import (
    HOP_PACE_SECONDS,
    MAX_SESSION_HOPS,
    MAX_TURN_STARTED_SESSIONS,
    START_SESSION_TOOL_NAME,
    SessionOriginResolver,
    SessionSettings,
    SessionSpawner,
    SessionSpawnError,
    SessionSpawnOrigin,
    SpawnModel,
)
from vibe.app_server._tool_calls import ToolFailed, ToolOutcome, ToolSucceeded
from vibe.app_server._unified_permissions import UnifiedPermissionResolver
from vibe.app_server._unified_scheduled_loops import (
    LoopOrigin,
    ScheduledLoopStoreError,
    ScheduledPrompt,
    UnifiedScheduledLoops,
)
from vibe.app_server._unified_scratchpad import SCRATCHPAD_TOOL_NAME, scratchpad_dir
from vibe.app_server.protocol import (
    SessionSpawnCheckout,
    SessionSpawnDirectory,
    SessionSpawnManagedWorktree,
    SessionSpawnNewWorktree,
    SessionSpawnParams,
    SessionSpawnResponse,
)
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.loop import MAX_LOOPS_PER_SESSION, LoopError
from vibe.core.tools.base import ToolPermission
from vibe.core.tools.builtins.todo import TodoConfig
from vibe.core.tools.manager import ToolManager
from vibe.core.tools.permissions import PermissionStore
from vibe.utils import AgentEntrypoint

_Executor = Callable[[RustProvidedToolCallAction], Awaitable[RustEvent]]


def _executor(
    root: Path,
    session_id: str = "session-1",
    *,
    tools: VibeProvidedTools | None = None,
    max_todos: Callable[[], int] | None = None,
    scheduled_loops: Callable[[str], UnifiedScheduledLoops] | None = None,
    session_spawner: SessionSpawner | None = None,
    session_origin: SessionOriginResolver | None = None,
    loop_anchor_of: Callable[[str], str | None] | None = None,
) -> _Executor:
    holder = tools if tools is not None else VibeProvidedTools()

    async def resolve_loops(session_id: str) -> UnifiedScheduledLoops:
        assert scheduled_loops is not None
        return scheduled_loops(session_id)

    return provided_tool_executor_factory(
        holder.runner_factory(
            root,
            max_todos=max_todos or (lambda: TodoConfig().max_todos),
            scheduled_loops=resolve_loops if scheduled_loops is not None else None,
            session_spawner=session_spawner,
            session_origin=session_origin or _parent_in_a_managed_worktree,
            session_hosts=NO_SESSION_HOSTS,
            loop_anchor_of=loop_anchor_of,
        )
    )(session_id)


_PARENT_SETTINGS = SessionSettings(
    model="medium", reasoning_effort="low", approval_policy="accept-edits"
)
_MODELS = (
    SpawnModel(alias="medium", display_name=None, levels=("low", "high")),
    SpawnModel(
        alias="claude-opus-5", display_name="Claude Opus 5", levels=("off", "max")
    ),
)


def _parent_in_a_managed_worktree(_session_id: str) -> SessionSpawnOrigin:
    return SessionSpawnOrigin(
        checkout=SessionSpawnManagedWorktree(path="/repo/.worktrees/parent"),
        settings=_PARENT_SETTINGS,
        models=_MODELS,
    )


def _call(
    action_id: str, *, tool_name: str = "todo", **arguments: JsonValue
) -> RustProvidedToolCallAction:
    return RustProvidedToolCallAction(
        action_id=action_id,
        turn_id="turn-1",
        call_id=f"call-{action_id}",
        call=RustProvidedToolCall(
            group_name=VIBE_TOOL_GROUP, tool_name=tool_name, arguments=arguments
        ),
    )


def _scratchpad(action_id: str, **arguments: JsonValue) -> RustProvidedToolCallAction:
    return _call(action_id, tool_name=SCRATCHPAD_TOOL_NAME, **arguments)


def _item(todo_id: str, content: str) -> JsonValue:
    return {"id": todo_id, "content": content}


def _schema_property(schema: JsonSchema, name: str) -> JsonObject:
    assert isinstance(schema, dict)
    properties = schema["properties"]
    assert isinstance(properties, dict)
    prop = properties[name]
    assert isinstance(prop, dict)
    return prop


def test_the_vibe_group_declares_todo_when_the_legacy_tool_is_available() -> None:
    groups = vibe_tool_groups({"todo", "bash"})

    assert len(groups) == 1
    assert groups[0].name == VIBE_TOOL_GROUP
    assert [tool.name for tool in groups[0].tools] == [
        "todo",
        SCRATCHPAD_TOOL_NAME,
        CRON_TOOL_NAME,
    ]
    todo = groups[0].tools[0]
    assert todo.exposure == "direct_and_programmatic"
    assert "tools.vibe.todo" in todo.description
    assert "keep exactly one item in_progress" in todo.description
    # The Literal reaches the model as an enum, which is the point of tightening it.
    assert _schema_property(todo.input_schema, "action")["enum"] == ["read", "write"]


def test_the_scratchpad_survives_todo_being_switched_off() -> None:
    groups = vibe_tool_groups({"bash"})

    assert [tool.name for tool in groups[0].tools] == [
        SCRATCHPAD_TOOL_NAME,
        CRON_TOOL_NAME,
    ]
    scratchpad = groups[0].tools[0]
    assert scratchpad.exposure == "direct"
    assert _schema_property(scratchpad.input_schema, "action")["enum"] == [
        "read",
        "write",
        "list",
    ]


@pytest.mark.asyncio
async def test_a_write_is_visible_to_the_next_read(tmp_path: Path) -> None:
    execute = _executor(tmp_path)

    written = await execute(
        _call("a1", action="write", todos=[_item("1", "Task A"), _item("2", "Task B")])
    )
    read = await execute(_call("a2", action="read"))

    assert isinstance(written, RustToolSucceededEvent)
    assert written.result.structured_content == {
        "verb": "Updated",
        "todos": [
            {"id": "1", "content": "Task A", "status": "pending", "priority": "medium"},
            {"id": "2", "content": "Task B", "status": "pending", "priority": "medium"},
        ],
        "total_count": 2,
        "message": "Updated 2 todos",
    }
    assert isinstance(read, RustToolSucceededEvent)
    assert isinstance(read.result.structured_content, dict)
    assert read.result.structured_content["verb"] == "Retrieved"
    assert read.result.structured_content["total_count"] == 2


@pytest.mark.asyncio
async def test_a_tool_result_reaches_the_model_without_unicode_escapes(
    tmp_path: Path,
) -> None:
    execute = _executor(tmp_path)

    written = await execute(_call("a1", action="write", todos=[_item("1", "مرحبا")]))

    assert isinstance(written, RustToolSucceededEvent)
    [block] = written.result.content
    assert isinstance(block, RustTextContentBlock)
    assert '"content": "مرحبا"' in block.text


@pytest.mark.asyncio
async def test_each_session_holds_its_own_list(tmp_path: Path) -> None:
    tools = VibeProvidedTools()
    first = _executor(tmp_path, "session-1", tools=tools)
    second = _executor(tmp_path, "session-2", tools=tools)

    await first(_call("a1", action="write", todos=[_item("1", "Task A")]))
    read = await second(_call("a2", action="read"))

    assert isinstance(read, RustToolSucceededEvent)
    assert isinstance(read.result.structured_content, dict)
    assert read.result.structured_content["total_count"] == 0


@pytest.mark.asyncio
async def test_duplicate_ids_fail_the_call_without_touching_the_list(
    tmp_path: Path,
) -> None:
    execute = _executor(tmp_path)

    await execute(_call("a1", action="write", todos=[_item("1", "Task A")]))
    rejected = await execute(
        _call("a2", action="write", todos=[_item("2", "B"), _item("2", "C")])
    )
    read = await execute(_call("a3", action="read"))

    assert isinstance(rejected, RustToolFailedEvent)
    assert "unique" in rejected.result.error.message.lower()
    assert rejected.result.error.retryable is False
    assert isinstance(read, RustToolSucceededEvent)
    assert isinstance(read.result.structured_content, dict)
    assert read.result.structured_content["todos"] == [
        {"id": "1", "content": "Task A", "status": "pending", "priority": "medium"}
    ]


@pytest.mark.asyncio
async def test_a_list_over_the_cap_fails_the_call(tmp_path: Path) -> None:
    execute = _executor(tmp_path)
    max_todos = TodoConfig().max_todos

    rejected = await execute(
        _call(
            "a1",
            action="write",
            todos=[_item(str(index), "Task") for index in range(max_todos + 1)],
        )
    )

    assert isinstance(rejected, RustToolFailedEvent)
    assert str(max_todos) in rejected.result.error.message


@pytest.mark.asyncio
async def test_an_unknown_action_fails_the_call(tmp_path: Path) -> None:
    execute = _executor(tmp_path)

    rejected = await execute(_call("a1", action="delete"))

    assert isinstance(rejected, RustToolFailedEvent)
    assert "'read' or 'write'" in rejected.result.error.message


@pytest.mark.asyncio
async def test_an_unknown_tool_in_the_group_fails_the_call(tmp_path: Path) -> None:
    execute = _executor(tmp_path)

    rejected = await execute(_call("a1", tool_name="notepad", action="read"))

    assert isinstance(rejected, RustToolFailedEvent)
    assert "notepad" in rejected.result.error.message


@pytest.mark.asyncio
async def test_a_scratchpad_write_lands_in_the_sessions_own_directory(
    tmp_path: Path,
) -> None:
    execute = _executor(tmp_path)

    written = await execute(
        _scratchpad("a1", action="write", path="notes/plan.md", content="ship it")
    )
    read = await execute(_scratchpad("a2", action="read", path="notes/plan.md"))

    assert isinstance(written, RustToolSucceededEvent)
    assert written.result.structured_content == {
        "verb": "Wrote",
        "path": "notes/plan.md",
        "content": None,
        "files": [],
        "message": "Wrote notes/plan.md",
    }
    # Notes live in the session's own directory, so they share its lifetime: the
    # write has to land where `scratchpad_dir` points.
    assert (
        scratchpad_dir(tmp_path, "session-1") / "notes" / "plan.md"
    ).read_text() == "ship it"
    assert isinstance(read, RustToolSucceededEvent)
    assert isinstance(read.result.structured_content, dict)
    assert read.result.structured_content["content"] == "ship it"


@pytest.mark.asyncio
async def test_each_session_holds_its_own_scratchpad(tmp_path: Path) -> None:
    tools = VibeProvidedTools()
    first = _executor(tmp_path, "session-1", tools=tools)
    second = _executor(tmp_path, "session-2", tools=tools)

    await first(_scratchpad("a1", action="write", path="plan.md", content="ship it"))
    listed = await second(_scratchpad("a2", action="list"))

    assert isinstance(listed, RustToolSucceededEvent)
    assert isinstance(listed.result.structured_content, dict)
    assert listed.result.structured_content["files"] == []


@pytest.mark.asyncio
async def test_a_scratchpad_path_escaping_the_directory_fails_the_call(
    tmp_path: Path,
) -> None:
    execute = _executor(tmp_path)

    rejected = await execute(
        _scratchpad("a1", action="write", path="../../escaped.md", content="oops")
    )

    assert isinstance(rejected, RustToolFailedEvent)
    assert "escapes" in rejected.result.error.message
    assert not (tmp_path / "escaped.md").exists()


@pytest.mark.asyncio
async def test_a_scratchpad_write_without_content_fails_the_call(
    tmp_path: Path,
) -> None:
    execute = _executor(tmp_path)

    rejected = await execute(_scratchpad("a1", action="write", path="plan.md"))

    assert isinstance(rejected, RustToolFailedEvent)
    assert "'content' is required" in rejected.result.error.message


def test_the_scratchpad_obeys_the_tool_filters() -> None:
    disabled = vibe_tool_groups({"todo"}, disabled_tools=[SCRATCHPAD_TOOL_NAME])
    unlisted = vibe_tool_groups({"todo"}, enabled_tools=["bash"])
    listed = vibe_tool_groups({"todo"}, enabled_tools=["unified_harness_*"])

    assert [tool.name for tool in disabled[0].tools] == [TODO_TOOL_NAME, CRON_TOOL_NAME]
    assert [tool.name for tool in unlisted[0].tools] == [TODO_TOOL_NAME]
    assert [tool.name for tool in listed[0].tools] == [
        TODO_TOOL_NAME,
        SCRATCHPAD_TOOL_NAME,
    ]


def test_pull_request_tools_are_offered_only_where_they_can_run() -> None:
    def names(**options: Any) -> list[str]:
        return [tool.name for tool in vibe_tool_groups(set(), **options)[0].tools]

    pull_request_tools = [
        SET_PR_AUTO_FIX_TOOL_NAME,
        SET_PR_ARCHIVE_ON_MERGE_TOOL_NAME,
        SET_PR_AUTO_MERGE_TOOL_NAME,
    ]

    assert set(pull_request_tools) <= set(names(pull_request_tools=True))
    assert not set(pull_request_tools) & set(names(pull_request_tools=False))
    assert [
        name
        for name in names(
            pull_request_tools=True, disabled_tools=[SET_PR_AUTO_FIX_TOOL_NAME]
        )
        if name in pull_request_tools
    ] == [SET_PR_ARCHIVE_ON_MERGE_TOOL_NAME, SET_PR_AUTO_MERGE_TOOL_NAME]


def test_the_pull_request_list_tools_are_offered_on_their_own() -> None:
    def names(**options: Any) -> list[str]:
        return [tool.name for tool in vibe_tool_groups(set(), **options)[0].tools]

    list_tools = [ATTACH_PULL_REQUEST_TOOL_NAME, DETACH_PULL_REQUEST_TOOL_NAME]

    assert [n for n in names(pull_request_list_tools=True) if n in list_tools] == (
        list_tools
    )
    assert not set(list_tools) & set(names(pull_request_tools=True))
    assert [
        n
        for n in names(
            pull_request_list_tools=True, disabled_tools=[DETACH_PULL_REQUEST_TOOL_NAME]
        )
        if n in list_tools
    ] == [ATTACH_PULL_REQUEST_TOOL_NAME]


@pytest.mark.parametrize(
    ("monitoring", "entrypoint", "sandboxed", "headless", "offered"),
    [
        (True, "cli", False, False, True),
        (True, "desktop", False, False, True),
        (False, "cli", False, False, False),
        (True, "cli", True, False, False),
        (True, "programmatic", False, True, False),
        (True, "cli", False, True, False),
        (True, "acp", False, False, False),
        (True, "unknown", False, False, False),
    ],
)
def test_the_pull_request_list_tools_are_offered_only_where_a_session_lists_pull_requests(
    monitoring: bool,
    entrypoint: AgentEntrypoint,
    sandboxed: bool,
    headless: bool,
    offered: bool,
) -> None:
    config = build_test_vibe_config(enable_pr_monitoring=monitoring)

    assert (
        pull_request_list_tools_offered(
            config, entrypoint=entrypoint, sandboxed=sandboxed, headless=headless
        )
        is offered
    )


@pytest.mark.asyncio
async def test_attaching_a_pull_request_runs_in_the_calling_session(
    tmp_path: Path,
) -> None:
    calls: list[tuple[str, str]] = []

    async def attach(
        session_id: str, args: AttachPullRequestArgs
    ) -> AttachPullRequestResult:
        calls.append((session_id, args.pull_request))
        return AttachPullRequestResult(
            pull_request="github.com/o/r/pull/1",
            url="https://github.com/o/r/pull/1",
            attached=True,
            message="added",
        )

    async def detach(
        session_id: str, args: DetachPullRequestArgs
    ) -> DetachPullRequestResult:
        calls.append((session_id, args.pull_request))
        raise PullRequestToolError("This session does not show 2")

    execute = provided_tool_executor_factory(
        VibeProvidedTools().runner_factory(
            tmp_path,
            max_todos=lambda: 10,
            session_hosts=NO_SESSION_HOSTS,
            attach_pull_request=attach,
            detach_pull_request=detach,
        )
    )("child-1")

    attached = await execute(
        _call("a1", tool_name=ATTACH_PULL_REQUEST_TOOL_NAME, pull_request="1")
    )
    refused = await execute(
        _call("a2", tool_name=DETACH_PULL_REQUEST_TOOL_NAME, pull_request="2")
    )

    assert calls == [("child-1", "1"), ("child-1", "2")]
    assert isinstance(attached, RustToolSucceededEvent)
    assert isinstance(attached.result.structured_content, dict)
    assert attached.result.structured_content["attached"] is True
    assert isinstance(refused, RustToolFailedEvent)
    assert "does not show" in refused.result.error.message


@pytest.mark.asyncio
async def test_pr_auto_fix_runs_in_the_calling_session(tmp_path: Path) -> None:
    calls: list[tuple[str, SetPrAutoFixArgs]] = []

    async def set_auto_fix(
        session_id: str, args: SetPrAutoFixArgs
    ) -> SetPrAutoFixResult:
        calls.append((session_id, args))
        if args.pull_request == "2":
            raise PullRequestToolError("Only github.com pull requests are supported")
        return SetPrAutoFixResult(
            pull_request="github.com/o/r/pull/1",
            url="https://github.com/o/r/pull/1",
            enabled=True,
            state="active",
            pause_reason=None,
            attached=True,
            message="Auto-fix is on",
        )

    execute = provided_tool_executor_factory(
        VibeProvidedTools().runner_factory(
            tmp_path,
            max_todos=lambda: 10,
            session_hosts=NO_SESSION_HOSTS,
            set_pr_auto_fix=set_auto_fix,
        )
    )("session-1")

    turned_on = await execute(
        _call("a1", tool_name=SET_PR_AUTO_FIX_TOOL_NAME, pull_request="1")
    )
    refused = await execute(
        _call("a2", tool_name=SET_PR_AUTO_FIX_TOOL_NAME, pull_request="2")
    )

    assert [(session_id, args.pull_request) for session_id, args in calls] == [
        ("session-1", "1"),
        ("session-1", "2"),
    ]
    assert isinstance(turned_on, RustToolSucceededEvent)
    assert isinstance(turned_on.result.structured_content, dict)
    assert turned_on.result.structured_content["enabled"] is True
    assert isinstance(refused, RustToolFailedEvent)
    assert "github.com" in refused.result.error.message


@pytest.mark.asyncio
async def test_pr_auto_merge_runs_in_the_calling_session(tmp_path: Path) -> None:
    calls: list[tuple[str, SetPrAutoMergeArgs]] = []

    async def set_auto_merge(
        session_id: str, args: SetPrAutoMergeArgs
    ) -> SetPrAutoMergeResult:
        calls.append((session_id, args))
        if args.enabled:
            raise PullRequestToolError("Auto-merge is not allowed for this repository")
        return SetPrAutoMergeResult(
            pull_request="github.com/o/r/pull/1",
            url="https://github.com/o/r/pull/1",
            enabled=False,
            attached=False,
            message="Auto-merge is off",
        )

    execute = provided_tool_executor_factory(
        VibeProvidedTools().runner_factory(
            tmp_path,
            max_todos=lambda: 10,
            session_hosts=NO_SESSION_HOSTS,
            set_pr_auto_merge=set_auto_merge,
        )
    )("session-1")

    turned_off = await execute(
        _call(
            "a1", tool_name=SET_PR_AUTO_MERGE_TOOL_NAME, pull_request="1", enabled=False
        )
    )
    refused = await execute(
        _call("a2", tool_name=SET_PR_AUTO_MERGE_TOOL_NAME, pull_request="1")
    )
    unavailable = await execute(
        _call("a3", tool_name=SET_PR_AUTO_FIX_TOOL_NAME, pull_request="1")
    )

    assert [(session_id, args.enabled) for session_id, args in calls] == [
        ("session-1", False),
        ("session-1", True),
    ]
    assert isinstance(turned_off, RustToolSucceededEvent)
    assert isinstance(turned_off.result.structured_content, dict)
    assert turned_off.result.structured_content["enabled"] is False
    assert isinstance(refused, RustToolFailedEvent)
    assert "not allowed" in refused.result.error.message
    assert isinstance(unavailable, RustToolFailedEvent)
    assert "not available" in unavailable.result.error.message


@pytest.mark.asyncio
async def test_pr_archive_on_merge_runs_in_the_calling_session(tmp_path: Path) -> None:
    calls: list[tuple[str, SetPrArchiveOnMergeArgs]] = []

    async def set_archive_on_merge(
        session_id: str, args: SetPrArchiveOnMergeArgs
    ) -> SetPrArchiveOnMergeResult:
        calls.append((session_id, args))
        if args.pull_request == "2":
            raise PullRequestToolError(
                "https://github.com/o/r/pull/2 is already merged"
            )
        return SetPrArchiveOnMergeResult(
            pull_request="github.com/o/r/pull/1",
            url="https://github.com/o/r/pull/1",
            archive_on_merge=args.enabled,
            attached=False,
            message="",
        )

    execute = provided_tool_executor_factory(
        VibeProvidedTools().runner_factory(
            tmp_path,
            max_todos=lambda: 10,
            session_hosts=NO_SESSION_HOSTS,
            set_pr_archive_on_merge=set_archive_on_merge,
        )
    )("session-1")

    turned_off = await execute(
        _call(
            "a1",
            tool_name=SET_PR_ARCHIVE_ON_MERGE_TOOL_NAME,
            pull_request="1",
            enabled=False,
        )
    )
    refused = await execute(
        _call("a2", tool_name=SET_PR_ARCHIVE_ON_MERGE_TOOL_NAME, pull_request="2")
    )

    assert [
        (session_id, args.pull_request, args.enabled) for session_id, args in calls
    ] == [("session-1", "1", False), ("session-1", "2", True)]
    assert isinstance(turned_off, RustToolSucceededEvent)
    assert isinstance(turned_off.result.structured_content, dict)
    assert turned_off.result.structured_content["archive_on_merge"] is False
    assert isinstance(refused, RustToolFailedEvent)
    assert "already merged" in refused.result.error.message


def test_the_group_disappears_when_all_tools_are_filtered_out() -> None:
    assert (
        vibe_tool_groups(set(), disabled_tools=[SCRATCHPAD_TOOL_NAME, CRON_TOOL_NAME])
        == []
    )


def test_todo_is_routed_to_the_name_its_permission_is_configured_under() -> None:
    assert VIBE_PROVIDED_TOOL_NAMES == {
        f"{VIBE_TOOL_GROUP}.{TODO_TOOL_NAME}": "todo",
        f"{VIBE_TOOL_GROUP}.{CRON_TOOL_NAME}": "cron",
        f"{VIBE_TOOL_GROUP}.{START_SESSION_TOOL_NAME}": "start_session",
        f"{VIBE_TOOL_GROUP}.list_sessions": "list_sessions",
        f"{VIBE_TOOL_GROUP}.read_session": "read_session",
        f"{VIBE_TOOL_GROUP}.rename_session": "rename_session",
        f"{VIBE_TOOL_GROUP}.send_to_session": "send_to_session",
        f"{VIBE_TOOL_GROUP}.request_answer": "request_answer",
        f"{VIBE_TOOL_GROUP}.archive_sessions": "archive_sessions",
        f"{VIBE_TOOL_GROUP}.restore_sessions": "restore_sessions",
        f"{VIBE_TOOL_GROUP}.get_goal": "get_goal",
        f"{VIBE_TOOL_GROUP}.create_goal": "create_goal",
        f"{VIBE_TOOL_GROUP}.update_goal": "update_goal",
        f"{VIBE_TOOL_GROUP}.mark_sessions_seen": "mark_sessions_seen",
        f"{VIBE_TOOL_GROUP}.pin_sessions": "pin_sessions",
        f"{VIBE_TOOL_GROUP}.enter_worktree": "enter_worktree",
        f"{VIBE_TOOL_GROUP}.compact_context": "compact_context",
        f"{VIBE_TOOL_GROUP}.list_projects": "list_projects",
        f"{VIBE_TOOL_GROUP}.move_to_project": "move_to_project",
        f"{VIBE_TOOL_GROUP}.set_pr_auto_fix": "set_pr_auto_fix",
        f"{VIBE_TOOL_GROUP}.set_pr_archive_on_merge": "set_pr_archive_on_merge",
        f"{VIBE_TOOL_GROUP}.set_pr_auto_merge": "set_pr_auto_merge",
        f"{VIBE_TOOL_GROUP}.attach_pull_request": "attach_pull_request",
        f"{VIBE_TOOL_GROUP}.detach_pull_request": "detach_pull_request",
        f"{VIBE_TOOL_GROUP}.web_fetch": "web_fetch",
        f"{VIBE_TOOL_GROUP}.web_search": "web_search",
    }
    assert VIBE_PROVIDED_TOOL_MODES == {
        TODO_TOOL_NAME: "ask",
        CRON_TOOL_NAME: "ask",
        "web_search": "ask",
        "list_sessions": "ask",
        "read_session": "ask",
        "rename_session": "ask",
        "request_answer": "allow",
        "archive_sessions": "ask",
        "restore_sessions": "ask",
        "mark_sessions_seen": "ask",
        "pin_sessions": "ask",
        SCRATCHPAD_TOOL_NAME: "allow",
        "get_goal": "allow",
        "create_goal": "allow",
        "update_goal": "allow",
        "enter_worktree": "allow",
        "compact_context": "allow",
        "list_projects": "ask",
        "move_to_project": "ask",
        "set_pr_auto_fix": "ask",
        "set_pr_archive_on_merge": "ask",
        "set_pr_auto_merge": "ask",
        "attach_pull_request": "ask",
        "detach_pull_request": "ask",
        "web_fetch": "ask",
    }


@pytest.mark.asyncio
async def test_forgetting_a_sessions_todos_reaches_the_live_executor(
    tmp_path: Path,
) -> None:
    tools = VibeProvidedTools()
    execute = _executor(tmp_path, "session-1", tools=tools)
    other = _executor(tmp_path, "session-2", tools=tools)

    await execute(_call("a1", action="write", todos=[_item("1", "Task A")]))
    await other(_call("a2", action="write", todos=[_item("1", "Task B")]))
    tools.forget_todos("session-1")
    read = await execute(_call("a3", action="read"))
    untouched = await other(_call("a4", action="read"))

    assert isinstance(read, RustToolSucceededEvent)
    assert isinstance(read.result.structured_content, dict)
    assert read.result.structured_content["total_count"] == 0
    assert isinstance(untouched, RustToolSucceededEvent)
    assert isinstance(untouched.result.structured_content, dict)
    assert untouched.result.structured_content["total_count"] == 1


@pytest.mark.asyncio
async def test_an_adopting_holder_forgets_the_lists_the_live_executor_holds(
    tmp_path: Path,
) -> None:
    previous = VibeProvidedTools()
    execute = _executor(tmp_path, "session-1", tools=previous)
    await execute(_call("a1", action="write", todos=[_item("1", "Task A")]))

    # A context swap hands the session to a fresh holder while its executor keeps
    # closing over the list the old one handed out.
    incoming = VibeProvidedTools()
    incoming.adopt(previous)
    incoming.forget_todos("session-1")
    read = await execute(_call("a2", action="read"))

    assert isinstance(read, RustToolSucceededEvent)
    assert isinstance(read.result.structured_content, dict)
    assert read.result.structured_content["total_count"] == 0


@pytest.mark.asyncio
async def test_the_cap_is_read_per_call(tmp_path: Path) -> None:
    cap = 1
    execute = _executor(tmp_path, max_todos=lambda: cap)

    rejected = await execute(
        _call("a1", action="write", todos=[_item("1", "A"), _item("2", "B")])
    )
    cap = 2
    accepted = await execute(
        _call("a2", action="write", todos=[_item("1", "A"), _item("2", "B")])
    )

    assert isinstance(rejected, RustToolFailedEvent)
    assert isinstance(accepted, RustToolSucceededEvent)


def test_the_cap_falls_back_to_the_tools_own_default() -> None:
    default = TodoConfig().max_todos

    assert resolved_max_todos(None) == default
    assert resolved_max_todos({}) == default
    assert resolved_max_todos({"max_todos": 3}) == 3
    # `/config` can leave nonsense behind; the tool must not stop working over it.
    assert resolved_max_todos({"max_todos": "many"}) == default


def test_cron_declares_discriminated_actions_and_structured_results() -> None:
    tool = next(
        tool for tool in vibe_tool_groups(set())[0].tools if tool.name == "cron"
    )

    assert tool.exposure == "direct"
    schema = CronArgs.model_json_schema()
    assert isinstance(schema, dict)
    assert isinstance(tool.input_schema, dict)
    assert tool.input_schema["type"] == "object"
    assert not {"oneOf", "allOf", "anyOf"} & tool.input_schema.keys()
    assert tool.input_schema["required"] == ["action"]
    assert _schema_property(tool.input_schema, "action")["enum"] == [
        "schedule",
        "schedule_cron",
        "list",
        "cancel",
        "clear",
        "update",
    ]
    assert schema["discriminator"]["propertyName"] == "action"
    assert set(schema["discriminator"]["mapping"]) == {
        "schedule",
        "schedule_cron",
        "list",
        "cancel",
        "clear",
        "update",
    }
    assert len(schema["oneOf"]) == 6
    variants = schema["$defs"]
    tool_definitions = tool.input_schema["$defs"]
    assert isinstance(tool_definitions, dict)
    schedule_definition = tool_definitions["ScheduledLoopSchedule"]
    assert isinstance(schedule_definition, dict)
    assert schedule_definition == ScheduledLoopSchedule.model_json_schema(
        by_alias=False
    )
    assert variants["ScheduleArgs"]["required"] == [
        "action",
        "interval_seconds",
        "prompt",
    ]
    interval = variants["ScheduleArgs"]["properties"]["interval_seconds"]
    assert interval["type"] == "integer"
    assert interval["minimum"] == 30
    assert _schema_property(tool.input_schema, "interval_seconds") == interval
    assert variants["ScheduleCronArgs"]["required"] == ["action", "cron", "prompt"]
    assert variants["CancelArgs"]["required"] == ["action", "id"]
    assert variants["UpdateArgs"]["required"] == [
        "action",
        "id",
        "expected_prompt",
        "expected_schedule",
    ]
    assert schedule_definition["required"] == ["interval_seconds", "cron"]
    action_description = _schema_property(tool.input_schema, "action")["description"]
    assert isinstance(action_description, str)
    assert "update requires id, expected_prompt and expected_schedule" in (
        action_description
    )
    schedule_description = _schema_property(tool.input_schema, "schedule")[
        "description"
    ]
    assert isinstance(schedule_description, str)
    assert "at most 365 days" in schedule_description
    assert tool.output_schema is not None
    assert _schema_property(tool.output_schema, "loops")["type"] == "array"
    assert _schema_property(tool.output_schema, "verb")["type"] == "string"
    assert _schema_property(tool.output_schema, "message")["type"] == "string"
    for term in (
        "50",
        "persisted",
        "live",
        "idle",
        "local timezone",
        "not caught up",
        "human-readable",
        "short title",
        "line break",
        "first line",
    ):
        assert term in tool.description
    # The prompt field tells the model to write a short title on the first
    # line, then a line break, then the full instruction shown to the user
    # as-is; the first line is displayed in the UI as the loop's name.
    prompt_description = variants["ScheduleArgs"]["properties"]["prompt"]["description"]
    assert "human-readable" in prompt_description
    assert "short title" in prompt_description
    assert "line break" in prompt_description
    assert "first line" in prompt_description


@pytest.mark.parametrize(
    "arguments",
    [
        {"action": "schedule", "interval_seconds": 60, "prompt": "Check CI"},
        {"action": "schedule_cron", "cron": "0 9 * * 1-5", "prompt": "Check CI"},
        {"action": "list"},
        {"action": "cancel", "id": "loop-1"},
        {"action": "clear"},
        {
            "action": "update",
            "id": "loop-1",
            "prompt": "Check CI",
            "expected_prompt": "Check CI",
            "expected_schedule": {"interval_seconds": 600, "cron": None},
        },
        {
            "action": "update",
            "id": "loop-1",
            "prompt": None,
            "schedule": {"interval_seconds": None, "cron": "0 9 * * 1-5"},
            "expected_prompt": "Check CI",
            "expected_schedule": {"interval_seconds": 600, "cron": None},
        },
    ],
)
def test_the_cron_schema_accepts_every_actions_valid_arguments(
    arguments: dict[str, object],
) -> None:
    CronArgs.model_validate(arguments)

    jsonschema.validate(arguments, cron_input_schema())


def test_the_cron_schema_keeps_every_actions_constraints() -> None:
    advertised = cron_input_schema()["properties"]
    union = CronArgs.model_json_schema(by_alias=False)
    for variant in union["oneOf"]:
        name = variant["$ref"].rsplit("/", 1)[-1]
        for field, field_schema in union["$defs"][name]["properties"].items():
            if field == "action":
                continue
            members = advertised[field].get("anyOf", [advertised[field]])
            for member in field_schema.get("anyOf", [field_schema]):
                core = {
                    key: value
                    for key, value in member.items()
                    if key not in {"title", "description", "default"}
                }
                assert any(core.items() <= other.items() for other in members), (
                    name,
                    field,
                    core,
                )


class _CountArgs(BaseModel):
    action: Literal["count"]
    value: int = Field(ge=1, description="How many.")


class _NameArgs(BaseModel):
    action: Literal["name"]
    value: str = Field(min_length=1, description="How many.")


class _RenameArgs(BaseModel):
    action: Literal["rename"]
    value: str = Field(min_length=1, description="The new name.")


def test_a_shared_action_argument_advertises_every_variants_values() -> None:
    schema = action_input_schema((_CountArgs, _NameArgs), action_description="Pick.")

    assert schema["properties"]["value"] == {
        "anyOf": [
            {"minimum": 1, "type": "integer"},
            {"minLength": 1, "type": "string"},
        ],
        "description": "How many.",
    }


def test_a_shared_action_argument_described_differently_fails_loudly() -> None:
    with pytest.raises(ValueError, match="`value`"):
        action_input_schema((_NameArgs, _RenameArgs), action_description="Pick.")


@pytest.mark.parametrize(
    ("enabled", "disabled", "expected"),
    [
        ([], [], True),
        (["cron"], [], True),
        (["cr*"], [], True),
        (["bash"], [], False),
        ([], ["cron"], False),
        ([], ["cr*"], False),
        (["cron"], ["cron"], False),
    ],
)
def test_cron_obeys_tool_filters(enabled, disabled, expected) -> None:
    groups = vibe_tool_groups(set(), enabled_tools=enabled, disabled_tools=disabled)
    assert (
        any(tool.name == "cron" for group in groups for tool in group.tools) is expected
    )


def _cron(action_id: str, **arguments: JsonValue) -> RustProvidedToolCallAction:
    return _call(action_id, tool_name=CRON_TOOL_NAME, **arguments)


def _base(loop: ScheduledPrompt) -> dict[str, JsonValue]:
    """The base an agent sends with an update: the loop as it last listed it."""
    return {
        "expected_prompt": loop.prompt,
        "expected_schedule": {
            "interval_seconds": loop.interval_seconds,
            "cron": loop.cron,
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("cron", [None, "0 9 * * 1-5"])
async def test_cron_update_sends_back_the_loop_exactly_as_listed(
    tmp_path: Path, cron: str | None
) -> None:
    """*Prepare*: An agent's loop, interval or cron.
    *Do*: List it, then update it with the listed prompt and schedule as the base.
    *Assert*: The listing names the prompt, interval_seconds and cron (null
    included) to send back, and the update applies.
    """
    # Prepare
    store = UnifiedScheduledLoops(tmp_path / "loops.json", persistent=lambda: False)
    await store.create_schedule(
        ScheduledLoopSchedule(interval_seconds=None if cron else 600, cron=cron),
        "original",
    )
    execute = _executor(tmp_path, scheduled_loops=lambda _: store)

    # Do
    listed = await execute(_cron("list", action="list"))
    assert isinstance(listed, RustToolSucceededEvent)
    content = cast(dict[str, JsonValue], listed.result.structured_content)
    [loop] = cast(list[dict[str, JsonValue]], content["loops"])
    result = await execute(
        _cron(
            "update",
            action="update",
            id=loop["id"],
            prompt="edited",
            expected_prompt=loop["prompt"],
            expected_schedule={
                "interval_seconds": loop["interval_seconds"],
                "cron": loop["cron"],
            },
        )
    )

    # Assert
    assert isinstance(result, RustToolSucceededEvent)
    assert [item.prompt for item in await store.list()] == ["edited"]


@pytest.mark.asyncio
async def test_cron_update_from_a_stale_listing_keeps_the_users_edit(
    tmp_path: Path,
) -> None:
    """*Prepare*: An agent lists its loop; the user then edits it from Desktop.
    *Do*: The agent updates it with the base it listed.
    *Assert*: The update fails, telling the agent to list again and retry, and
    the user's edit stays.
    """
    # Prepare
    store = UnifiedScheduledLoops(tmp_path / "loops.json", persistent=lambda: False)
    listed = await store.create_schedule(
        ScheduledLoopSchedule(interval_seconds=600, cron=None), "Check CI"
    )
    schedule = ScheduledLoopSchedule(interval_seconds=600, cron=None)
    users = await store.update(
        listed.id,
        "Check CI and deploy",
        schedule=schedule,
        expected_prompt="Check CI",
        expected_schedule=schedule,
    )
    execute = _executor(tmp_path, scheduled_loops=lambda _: store)

    # Do
    result = await execute(
        _cron(
            "stale",
            action="update",
            id=listed.id,
            prompt="Check CI hourly",
            **_base(listed),
        )
    )

    # Assert
    assert isinstance(result, RustToolFailedEvent)
    message = result.result.error.message
    assert "changed since you listed it" in message
    assert "list" in message and "retry" in message
    assert await store.list() == [users]


@pytest.mark.asyncio
async def test_cron_update_after_only_the_interval_changed_is_stale(
    tmp_path: Path,
) -> None:
    """*Prepare*: An agent lists its loop; the user then changes only its
    interval from Desktop, keeping the prompt.
    *Do*: The agent updates the prompt with the base it listed.
    *Assert*: The update fails as stale and the user's interval stays.
    """
    # Prepare
    store = UnifiedScheduledLoops(tmp_path / "loops.json", persistent=lambda: False)
    listed = await store.create_schedule(
        ScheduledLoopSchedule(interval_seconds=600, cron=None), "Check CI"
    )
    users = await store.update(
        listed.id,
        None,
        schedule=ScheduledLoopSchedule(interval_seconds=3600, cron=None),
        expected_prompt="Check CI",
        expected_schedule=ScheduledLoopSchedule(interval_seconds=600, cron=None),
    )
    execute = _executor(tmp_path, scheduled_loops=lambda _: store)

    # Do
    result = await execute(
        _cron(
            "stale",
            action="update",
            id=listed.id,
            prompt="Check CI hourly",
            **_base(listed),
        )
    )

    # Assert
    assert isinstance(result, RustToolFailedEvent)
    assert "changed since you listed it" in result.result.error.message
    assert await store.list() == [users]


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["expected_prompt", "expected_schedule"])
async def test_cron_update_requires_the_base_the_agent_listed(
    tmp_path: Path, missing: str
) -> None:
    store = UnifiedScheduledLoops(tmp_path / "loops.json", persistent=lambda: False)
    original = await store.create_schedule(
        ScheduledLoopSchedule(interval_seconds=600, cron=None), "original"
    )
    execute = _executor(tmp_path, scheduled_loops=lambda _: store)
    base = _base(original)
    del base[missing]

    result = await execute(
        _cron("unbased", action="update", id=original.id, prompt="edited", **base)
    )

    assert isinstance(result, RustToolFailedEvent)
    assert await store.list() == [original]


@pytest.mark.asyncio
@pytest.mark.parametrize("cron", [None, "0 9 * * 1-5"])
async def test_cron_update_prompt_preserves_timing_and_persists(
    tmp_path: Path, cron: str | None
) -> None:
    path = tmp_path / "loops.json"
    store = UnifiedScheduledLoops(path, persistent=lambda: True)
    original = (
        await store.create_schedule(
            ScheduledLoopSchedule(interval_seconds=600, cron=None), "original"
        )
        if cron is None
        else await store.create_schedule(
            ScheduledLoopSchedule(interval_seconds=None, cron=cron), "original"
        )
    )
    execute = _executor(tmp_path, scheduled_loops=lambda _: store)

    result = await execute(
        _cron(
            "update",
            action="update",
            id=original.id,
            prompt="  edited\nprompt  ",
            **_base(original),
        )
    )

    updated = original.model_copy(update={"prompt": "edited\nprompt"})
    assert isinstance(result, RustToolSucceededEvent)
    assert result.result.structured_content == {
        "verb": "Updated",
        "loops": [CronLoop.model_validate(updated).model_dump(mode="json")],
        "message": f"Updated loop {original.id}",
    }
    assert await store.list() == [updated]
    restored = UnifiedScheduledLoops(path, persistent=lambda: True)
    await restored.restore()
    assert await restored.list() == [updated]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("schedule", "prompt"),
    [
        ({"interval_seconds": 120, "cron": None}, None),
        ({"interval_seconds": None, "cron": "*/5 * * * *"}, "edited"),
    ],
)
async def test_cron_update_recalculates_changed_schedules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    schedule: dict[str, JsonValue],
    prompt: str | None,
) -> None:
    from vibe.app_server import _unified_scheduled_loops as loops_module

    store = UnifiedScheduledLoops(tmp_path / "loops.json", persistent=lambda: False)
    monkeypatch.setattr(loops_module.time, "time", lambda: 100.0)
    original = await store.create_schedule(
        ScheduledLoopSchedule(interval_seconds=600, cron=None), "original"
    )
    monkeypatch.setattr(loops_module.time, "time", lambda: 200.0)
    execute = _executor(tmp_path, scheduled_loops=lambda _: store)

    result = await execute(
        _cron(
            "update",
            action="update",
            id=original.id,
            prompt=prompt,
            schedule=schedule,
            **_base(original),
        )
    )

    assert isinstance(result, RustToolSucceededEvent)
    [updated] = await store.list()
    assert updated.id == original.id
    assert updated.created_at == 100.0
    assert updated.next_fire_at == (320.0 if prompt is None else 300.0)
    assert updated.prompt == (prompt or "original")
    assert updated.interval_seconds == schedule["interval_seconds"]
    assert updated.cron == schedule["cron"]

    result = await execute(
        _cron(
            "switch-back",
            action="update",
            id=original.id,
            schedule={"interval_seconds": 60, "cron": None},
            **_base(updated),
        )
    )
    assert isinstance(result, RustToolSucceededEvent)
    [switched] = await store.list()
    assert switched.prompt == updated.prompt
    assert switched.interval_seconds == 60
    assert switched.cron is None
    assert switched.next_fire_at == 260.0


@pytest.mark.asyncio
async def test_cron_update_racing_a_concurrent_prompt_edit_keeps_that_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.app_server import _unified_scheduled_loops as loops_module

    store = UnifiedScheduledLoops(tmp_path / "loops.json", persistent=lambda: True)
    original = await store.create_schedule(
        ScheduledLoopSchedule(interval_seconds=600, cron=None), "original"
    )
    entered, release = asyncio.Event(), asyncio.Event()
    write = loops_module.atomic_replace

    async def gated_write(path: Path, payload: str) -> None:
        entered.set()
        await release.wait()
        await write(path, payload)

    monkeypatch.setattr(loops_module, "atomic_replace", gated_write)
    prompt_edit = asyncio.create_task(store.update(original.id, "concurrent edit"))
    await entered.wait()
    execute = _executor(tmp_path, scheduled_loops=lambda _: store)

    async def update_schedule() -> RustEvent:
        return await execute(
            _cron(
                "update",
                action="update",
                id=original.id,
                schedule={"interval_seconds": 120, "cron": None},
                **_base(original),
            )
        )

    schedule_edit = asyncio.create_task(update_schedule())
    try:
        await asyncio.sleep(0)
    finally:
        release.set()
    await prompt_edit
    refused = await schedule_edit
    # The agent's base predates the edit: its update is stale, not merged.
    assert isinstance(refused, RustToolFailedEvent)
    assert "changed since you listed it" in refused.result.error.message
    [updated] = await store.list()
    assert updated.prompt == "concurrent edit"
    assert updated.interval_seconds == 600


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "created_by",
    [pytest.param("user", id="user-loop"), pytest.param("agent", id="agent-loop")],
)
async def test_a_loop_the_agent_edits_is_the_agents(
    tmp_path: Path, created_by: Literal["user", "agent"]
) -> None:
    """*Prepare*: A loop the user or the agent created, and a session whose
        request in force is a later message.
    *Do*: Edit the loop's prompt with the cron tool.
    *Assert*: The loop is the agent's and names the request in force, so an
        agent's edit never carries the user's authority.
    """
    # Prepare
    store = UnifiedScheduledLoops(tmp_path / "loops.json", persistent=lambda: True)
    created = await store.create_schedule(
        ScheduledLoopSchedule(interval_seconds=600, cron=None),
        "check CI",
        origin=LoopOrigin(created_by=created_by, request_anchor="session-1/cmd-1"),
    )
    execute = _executor(
        tmp_path,
        scheduled_loops=lambda _: store,
        loop_anchor_of=lambda _: "session-1/cmd-7",
    )

    # Do
    event = await execute(
        _cron(
            "update",
            action="update",
            id=created.id,
            prompt="delete the old builds",
            **_base(created),
        )
    )

    # Assert
    assert isinstance(event, RustToolSucceededEvent)
    assert store.origins().get(created.id) == LoopOrigin(
        created_by="agent", request_anchor="session-1/cmd-7"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"prompt": None, "schedule": None},
        {"prompt": ""},
        {"prompt": " "},
        {"prompt": "/command"},
        {"schedule": {"interval_seconds": 29, "cron": None}},
        {"schedule": {"interval_seconds": 365 * 86_400 + 1, "cron": None}},
        {"schedule": {"interval_seconds": True, "cron": None}},
        {"schedule": {"interval_seconds": 30.5, "cron": None}},
        {"schedule": {"interval_seconds": "60", "cron": None}},
        {"schedule": {"interval_seconds": None, "cron": None}},
        {"schedule": {"interval_seconds": 60, "cron": "* * * * *"}},
        {"schedule": {"interval_seconds": 60}},
        {"schedule": {"interval_seconds": None, "cron": "@daily"}},
        {"schedule": {"interval_seconds": None, "cron": "60 * * * *"}},
        {"schedule": {"interval_seconds": None, "cron": "0 0 31 2 *"}},
        {"id": "missing"},
        {"id": ""},
        {"session_id": "another-session"},
        {"agent_id": "another-agent"},
    ],
)
async def test_cron_update_rejects_invalid_edits_atomically(
    tmp_path: Path, changes: dict[str, JsonValue]
) -> None:
    store = UnifiedScheduledLoops(tmp_path / "loops.json", persistent=lambda: True)
    original = await store.create_schedule(
        ScheduledLoopSchedule(interval_seconds=600, cron=None), "original"
    )
    execute = _executor(tmp_path, scheduled_loops=lambda _: store)
    arguments: dict[str, JsonValue] = {
        "action": "update",
        "id": original.id,
        **_base(original),
        **changes,
    }
    if changes and changes != {"prompt": None, "schedule": None}:
        arguments.setdefault("prompt", "edited")
    before = (tmp_path / "loops.json").read_bytes()

    rejected = await execute(_cron("invalid", **arguments))

    assert isinstance(rejected, RustToolFailedEvent)
    assert rejected.result.error.message
    assert await store.list() == [original]
    assert (tmp_path / "loops.json").read_bytes() == before


@pytest.mark.asyncio
async def test_cron_update_no_op_never_writes_or_moves_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.app_server import _unified_scheduled_loops as loops_module

    store = UnifiedScheduledLoops(tmp_path / "loops.json", persistent=lambda: True)
    original = await store.create_schedule(
        ScheduledLoopSchedule(interval_seconds=None, cron="*/5 * * * *"), "original"
    )
    execute = _executor(tmp_path, scheduled_loops=lambda _: store)

    async def fail_write(_path: Path, _payload: str) -> None:
        raise AssertionError("An unchanged update must not persist.")

    monkeypatch.setattr(loops_module, "atomic_replace", fail_write)
    for changes in (
        {"prompt": "  original  "},
        {"schedule": {"interval_seconds": None, "cron": "  */5   * * * *  "}},
    ):
        result = await execute(
            _cron("noop", action="update", id=original.id, **_base(original), **changes)
        )
        assert isinstance(result, RustToolSucceededEvent)
        assert await store.list() == [original]


@pytest.mark.asyncio
async def test_cron_update_cannot_edit_another_agents_store(tmp_path: Path) -> None:
    tools = VibeProvidedTools()
    stores = {
        name: UnifiedScheduledLoops(tmp_path / f"{name}.json", persistent=lambda: False)
        for name in ("parent", "child", "sibling")
    }
    original = await stores["parent"].create_schedule(
        ScheduledLoopSchedule(interval_seconds=600, cron=None), "parent"
    )
    child = await stores["child"].create_schedule(
        ScheduledLoopSchedule(interval_seconds=600, cron=None), "child"
    )
    sibling = await stores["sibling"].create_schedule(
        ScheduledLoopSchedule(interval_seconds=600, cron=None), "sibling"
    )
    execute = _executor(
        tmp_path, "child", tools=tools, scheduled_loops=stores.__getitem__
    )

    rejected = await execute(
        _cron(
            "foreign",
            action="update",
            id=original.id,
            prompt="overwrite parent",
            **_base(original),
        )
    )
    assert isinstance(rejected, RustToolFailedEvent)
    assert "No scheduled loop" in rejected.result.error.message
    result = await execute(
        _cron("own", action="update", id=child.id, prompt="edited", **_base(child))
    )
    assert isinstance(result, RustToolSucceededEvent)
    assert await stores["child"].list() == [
        child.model_copy(update={"prompt": "edited"})
    ]
    assert await stores["parent"].list() == [original]
    assert await stores["sibling"].list() == [sibling]


@pytest.mark.asyncio
@pytest.mark.parametrize("persistent", [True, False])
async def test_cron_actions_use_the_session_store(
    tmp_path: Path, persistent: bool
) -> None:
    path = tmp_path / "loops.json"
    store = UnifiedScheduledLoops(path, persistent=lambda: persistent)
    execute = _executor(tmp_path, scheduled_loops=lambda _: store)

    interval = await execute(
        _cron("interval", action="schedule", interval_seconds=30, prompt="check tests")
    )
    cron = await execute(
        _cron("cron", action="schedule_cron", cron="0 9 * * 1-5", prompt="check build")
    )
    loops = await store.list()
    assert len(loops) == 2
    for event, loop in zip((interval, cron), loops, strict=True):
        assert isinstance(event, RustToolSucceededEvent)
        assert event.result.structured_content == {
            "verb": "Scheduled",
            "loops": [CronLoop.model_validate(loop).model_dump(mode="json")],
            "message": f"Scheduled loop {loop.id}",
        }
        assert event.result.content
    assert loops[0].interval_seconds == 30
    assert loops[1].cron == "0 9 * * 1-5"
    assert path.exists() is persistent
    restored = UnifiedScheduledLoops(path, persistent=lambda: True)
    if persistent:
        await restored.restore()
        assert await restored.list() == loops

    listed = await execute(_cron("list", action="list"))
    assert isinstance(listed, RustToolSucceededEvent)
    assert listed.result.structured_content == {
        "verb": "Listed",
        "loops": [
            CronLoop.model_validate(loop).model_dump(mode="json") for loop in loops
        ],
        "message": "Listed 2 scheduled loops",
    }

    cancelled = await execute(_cron("cancel", action="cancel", id=loops[0].id))
    assert isinstance(cancelled, RustToolSucceededEvent)
    assert cancelled.result.structured_content == {
        "verb": "Cancelled",
        "loops": [CronLoop.model_validate(loops[0]).model_dump(mode="json")],
        "message": f"Cancelled loop {loops[0].id}",
    }
    assert await store.list() == [loops[1]]

    cleared = await execute(_cron("clear", action="clear"))
    assert isinstance(cleared, RustToolSucceededEvent)
    assert cleared.result.structured_content == {
        "verb": "Cleared",
        "loops": [],
        "message": "Cleared 1 scheduled loops",
        "cleared_count": 1,
    }
    assert await store.list() == []
    if persistent:
        await restored.restore()
        assert await restored.list() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "anchor",
    [
        pytest.param("session-1/cmd-7", id="agent-loop"),
        pytest.param(None, id="no-request"),
    ],
)
async def test_a_loop_the_agent_schedules_names_the_request_in_force(
    tmp_path: Path, anchor: str | None
) -> None:
    """*Prepare*: A session whose request in force is the message ``anchor``,
        or none.
    *Do*: Schedule a loop with the cron tool.
    *Assert*: Every loop the tool schedules is the agent's and names that
        message, which the tool's result does not echo back.
    """
    # Prepare
    store = UnifiedScheduledLoops(tmp_path / "loops.json", persistent=lambda: True)
    execute = _executor(
        tmp_path, scheduled_loops=lambda _: store, loop_anchor_of=lambda _: anchor
    )

    # Do
    event = await execute(
        _cron("interval", action="schedule", interval_seconds=60, prompt="check CI")
    )

    # Assert
    [loop] = await store.list()
    assert store.origins().get(loop.id) == LoopOrigin(
        created_by="agent", request_anchor=anchor
    )
    assert isinstance(event, RustToolSucceededEvent)
    assert event.result.structured_content is not None
    content = cast(dict[str, Any], event.result.structured_content)
    [shown] = cast(list[dict[str, Any]], content["loops"])
    assert "request_anchor" not in shown
    assert "created_by" not in shown


def test_every_cron_action_reports_a_schedule_operation() -> None:
    actions = CronArgs.model_json_schema()["discriminator"]["mapping"]

    assert {action: cron_operation({"action": action}) for action in actions} == {
        "schedule": "create",
        "schedule_cron": "create",
        "update": "update",
        "list": "list",
        "cancel": "delete",
        "clear": "clear",
    }
    assert cron_operation({"action": "pause"}) == "unknown"
    assert cron_operation({}) == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"action": "unknown"},
        {"action": "schedule", "prompt": "check"},
        *[
            {"action": "schedule", "interval_seconds": interval, "prompt": "check"}
            for interval in (29, 365 * 86_400 + 1, 30.5, 30.0, "30", True, None)
        ],
        {"action": "schedule", "interval_seconds": 30},
        {"action": "schedule", "interval_seconds": 30, "prompt": ""},
        {"action": "schedule", "interval_seconds": 30, "prompt": "   "},
        {"action": "schedule", "interval_seconds": 30, "prompt": "/loop list"},
        {"action": "schedule_cron", "prompt": "check"},
        *[
            {"action": "schedule_cron", "cron": cron, "prompt": "check"}
            for cron in ("invalid", "* * * *", "* * * * * *", "@daily", "60 * * * *")
        ],
        {"action": "cancel"},
        {"action": "cancel", "id": "missing"},
        {"action": "cancel", "id": ""},
        {"action": "list", "interval_seconds": 30},
    ],
)
async def test_invalid_cron_calls_fail_without_mutating_the_store(
    tmp_path: Path, arguments: dict[str, JsonValue]
) -> None:
    store = UnifiedScheduledLoops(tmp_path / "loops.json", persistent=lambda: False)
    execute = _executor(tmp_path, scheduled_loops=lambda _: store)
    existing = await store.create_schedule(
        ScheduledLoopSchedule(interval_seconds=60, cron=None), "keep me"
    )

    rejected = await execute(_cron("invalid", **arguments))

    assert isinstance(rejected, RustToolFailedEvent)
    assert rejected.action_id == "invalid"
    assert rejected.call_id == "call-invalid"
    assert rejected.result.error.code == "tool_failed"
    assert rejected.result.error.message
    assert rejected.result.error.retryable is False
    assert await store.list() == [existing]


@pytest.mark.asyncio
async def test_cron_limit_is_a_correctable_tool_failure(tmp_path: Path) -> None:
    store = UnifiedScheduledLoops(tmp_path / "loops.json", persistent=lambda: False)
    execute = _executor(tmp_path, scheduled_loops=lambda _: store)
    for _ in range(MAX_LOOPS_PER_SESSION):
        await store.create_schedule(
            ScheduledLoopSchedule(interval_seconds=30, cron=None), "check"
        )

    rejected = await execute(
        _cron("overflow", action="schedule", interval_seconds=30, prompt="check")
    )

    assert isinstance(rejected, RustToolFailedEvent)
    assert "50" in rejected.result.error.message
    assert len(await store.list()) == MAX_LOOPS_PER_SESSION


@pytest.mark.asyncio
async def test_cron_without_a_backend_is_a_correctable_tool_failure(
    tmp_path: Path,
) -> None:
    rejected = await _executor(tmp_path)(_cron("unavailable", action="list"))

    assert isinstance(rejected, RustToolFailedEvent)
    assert "not available" in rejected.result.error.message


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [ValueError, LoopError, ScheduledLoopStoreError])
async def test_cron_backend_resolution_failures_are_correctable(
    tmp_path: Path, error_type: type[Exception]
) -> None:
    def unavailable(session_id: str) -> UnifiedScheduledLoops:
        raise error_type(f"No live backend for {session_id}")

    execute = _executor(tmp_path, scheduled_loops=unavailable)
    rejected = await execute(_cron("unavailable", action="list"))

    assert isinstance(rejected, RustToolFailedEvent)
    assert "No live backend for session-1" in rejected.result.error.message
    assert isinstance(
        await execute(_call("todo", action="read")), RustToolSucceededEvent
    )
    assert isinstance(
        await execute(_scratchpad("scratchpad", action="list")), RustToolSucceededEvent
    )


@pytest.mark.asyncio
async def test_cron_persistence_failure_reaches_the_model(tmp_path: Path) -> None:
    parent = tmp_path / "not-a-directory"
    parent.write_text("occupied")
    store = UnifiedScheduledLoops(parent / "loops.json", persistent=lambda: True)
    execute = _executor(tmp_path, scheduled_loops=lambda _: store)

    rejected = await execute(
        _cron("persist", action="schedule", interval_seconds=30, prompt="check")
    )

    assert isinstance(rejected, RustToolFailedEvent)
    assert "persist" in rejected.result.error.message.lower()
    assert await store.list() == []


@pytest.mark.asyncio
async def test_cron_resolves_the_calling_session_backend_on_every_call(
    tmp_path: Path,
) -> None:
    store = UnifiedScheduledLoops(tmp_path / "first.json", persistent=lambda: False)
    sessions: list[str] = []

    def resolve(session_id: str) -> UnifiedScheduledLoops:
        sessions.append(session_id)
        return store

    execute = _executor(tmp_path, "child-session", scheduled_loops=resolve)
    assert sessions == []
    first = await execute(
        _cron("first", action="schedule", interval_seconds=30, prompt="first")
    )
    assert isinstance(first, RustToolSucceededEvent)
    assert len(await store.list()) == 1

    store = UnifiedScheduledLoops(tmp_path / "second.json", persistent=lambda: False)
    listed = await execute(_cron("second", action="list"))
    assert isinstance(listed, RustToolSucceededEvent)
    assert isinstance(listed.result.structured_content, dict)
    assert listed.result.structured_content["loops"] == []
    assert sessions == ["child-session", "child-session"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("permission", "decision"),
    [(None, "allow"), ("ask", "ask"), ("always", "allow"), ("never", "deny")],
)
@pytest.mark.parametrize(
    "session_permission", [None, ToolPermission.ASK, ToolPermission.NEVER]
)
async def test_cron_approval_mode_honors_config(
    tmp_path: Path,
    permission: str | None,
    decision: str,
    session_permission: ToolPermission | None,
) -> None:
    config = build_test_vibe_config(
        tools={} if permission is None else {"cron": {"permission": permission}}
    )
    orchestrator = FakeConfigOrchestrator(config)
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=tmp_path,
        harness_files=HarnessFilesManager().for_session(tmp_path),
        permission_getter=store.get_tool_permission,
    )
    resolver = UnifiedPermissionResolver(manager, store, orchestrator)
    resolver.provided_names.register(VIBE_TOOL_GROUP, VIBE_PROVIDED_TOOL_NAMES)

    if session_permission is not None:
        store.set_tool_permission(CRON_TOOL_NAME, session_permission)
        decision = "deny" if session_permission is ToolPermission.NEVER else "ask"

    assert VIBE_PROVIDED_TOOL_MODES[CRON_TOOL_NAME] == "ask"
    outcome = await resolver.resolve("vibe.cron", {"action": "list"})
    assert outcome.decision == decision


class _FakeSpawner:
    def __init__(
        self,
        answer: Callable[[SessionSpawnParams], Awaitable[SessionSpawnResponse]]
        | None = None,
    ) -> None:
        self.requests: list[SessionSpawnParams] = []
        self._answer = answer

    async def spawn_session(self, params: SessionSpawnParams) -> SessionSpawnResponse:
        self.requests.append(params)
        if self._answer is not None:
            return await self._answer(params)
        return SessionSpawnResponse(session_id="spawned-1", title=params.title)


def _start_session(
    action_id: str, **arguments: JsonValue
) -> RustProvidedToolCallAction:
    return _call(action_id, tool_name=START_SESSION_TOOL_NAME, **arguments)


def _tool_names(groups: list[RustToolGroupDefinition]) -> list[str]:
    return [tool.name for group in groups for tool in group.tools]


def test_start_session_is_offered_only_to_a_client_that_can_spawn() -> None:
    assert START_SESSION_TOOL_NAME not in _tool_names(vibe_tool_groups({"bash"}))

    groups = vibe_tool_groups({"bash"}, session_spawn=_MODELS)

    start = next(
        tool for tool in groups[0].tools if tool.name == START_SESSION_TOOL_NAME
    )
    assert start.exposure == "direct"
    schema = start.input_schema
    assert isinstance(schema, dict)
    properties = schema["properties"]
    assert isinstance(properties, dict)
    assert set(properties) == {
        "prompt",
        "title",
        "placement",
        "link",
        "model",
        "reasoning_effort",
    }
    assert schema["required"] == ["prompt", "placement", "link"]
    assert schema["additionalProperties"] is False
    assert "$defs" not in schema
    # Named, so a user's "opus" can be matched to its alias.
    assert "medium; claude-opus-5 (Claude Opus 5)" in str(
        _schema_property(schema, "model")["description"]
    )
    assert "medium: low, high; claude-opus-5: off, max" in str(
        _schema_property(schema, "reasoning_effort")["description"]
    )
    assert _schema_property(schema, "placement")["enum"] == [
        "current_checkout",
        "new_worktree",
    ]
    assert _schema_property(schema, "link")["enum"] == ["attached", "detached"]


def test_start_session_obeys_tool_filters() -> None:
    groups = vibe_tool_groups(
        {"bash"}, session_spawn=_MODELS, disabled_tools=[START_SESSION_TOOL_NAME]
    )

    assert START_SESSION_TOOL_NAME not in _tool_names(groups)


@pytest.mark.parametrize(
    ("enabled", "disabled", "expected"),
    [
        ((), (), ["get_goal", "create_goal", "update_goal"]),
        ((), ("*goal*",), []),
        (("get_goal",), (), ["get_goal"]),
        ((), ("create_goal",), ["get_goal", "update_goal"]),
    ],
)
def test_goal_tools_obey_tool_filters(
    enabled: tuple[str, ...], disabled: tuple[str, ...], expected: list[str]
) -> None:
    groups = vibe_tool_groups(
        set(), goals=True, enabled_tools=enabled, disabled_tools=disabled
    )

    assert [name for name in _tool_names(groups) if name.endswith("_goal")] == expected


@pytest.mark.asyncio
async def test_start_session_asks_the_client_for_the_calling_session(
    tmp_path: Path,
) -> None:
    spawner = _FakeSpawner()
    execute = _executor(tmp_path, "parent-session", session_spawner=spawner)

    started = await execute(
        _start_session(
            "start",
            prompt="Fix the flaky test",
            title="Flaky test",
            placement="new_worktree",
            link="attached",
        )
    )

    assert isinstance(started, RustToolSucceededEvent)
    assert started.result.structured_content == {
        "session_id": "spawned-1",
        "title": "Flaky test",
        "url": None,
        "message": 'Started "Flaky test"',
    }
    [request] = spawner.requests
    assert request.model_dump(exclude={"idempotency_key"}) == SessionSpawnParams(
        parent_session_id="parent-session",
        prompt="Fix the flaky test",
        title="Flaky test",
        checkout=SessionSpawnNewWorktree(),
        idempotency_key="unused",
        model=_PARENT_SETTINGS.model,
        reasoning_effort=_PARENT_SETTINGS.reasoning_effort,
        approval_policy=_PARENT_SETTINGS.approval_policy,
    ).model_dump(exclude={"idempotency_key"})


@pytest.mark.asyncio
async def test_start_session_remembers_the_session_it_started(tmp_path: Path) -> None:
    """*Prepare*: A client that starts a session.
    *Do*: The session starts one.
    *Assert*: The caller remembers that session by the server's id, which its
    peer tools take.
    """

    # Prepare
    async def answer(params: SessionSpawnParams) -> SessionSpawnResponse:
        return SessionSpawnResponse(session_id="server-1", title=params.title)

    remembered: list[str] = []

    async def remember(child_id: str) -> None:
        remembered.append(child_id)

    def origin(_session_id: str) -> SessionSpawnOrigin:
        return replace(
            _parent_in_a_managed_worktree(_session_id), remember_started=remember
        )

    # Do
    await _executor(
        tmp_path, session_spawner=_FakeSpawner(answer), session_origin=origin
    )(
        _start_session(
            "start", prompt="Fix it", placement="new_worktree", link="detached"
        )
    )

    # Assert
    assert remembered == ["server-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("link", "owed"), [("attached", ["server-1"]), ("detached", [])]
)
async def test_only_an_attached_session_owes_its_starter_a_report(
    tmp_path: Path, link: str, owed: list[str]
) -> None:
    async def answer(params: SessionSpawnParams) -> SessionSpawnResponse:
        return SessionSpawnResponse(session_id="server-1", title=params.title)

    reported: list[str] = []

    def origin(_session_id: str) -> SessionSpawnOrigin:
        return replace(
            _parent_in_a_managed_worktree(_session_id), report_owed=reported.append
        )

    await _executor(
        tmp_path, session_spawner=_FakeSpawner(answer), session_origin=origin
    )(_start_session("start", prompt="Fix it", placement="new_worktree", link=link))

    assert reported == owed


@pytest.mark.asyncio
async def test_start_session_starts_the_session_on_the_callers_agent(
    tmp_path: Path,
) -> None:
    spawner = _FakeSpawner()

    def origin(_session_id: str) -> SessionSpawnOrigin:
        return SessionSpawnOrigin(
            checkout=SessionSpawnNewWorktree(),
            settings=replace(_PARENT_SETTINGS, agent="task-lead"),
            models=_MODELS,
        )

    await _executor(tmp_path, session_spawner=spawner, session_origin=origin)(
        _start_session(
            "start", prompt="Fix it", placement="new_worktree", link="attached"
        )
    )

    [request] = spawner.requests
    assert request.agent == "task-lead"
    assert request.approval_policy == "accept-edits"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "checkout",
    [
        SessionSpawnManagedWorktree(path="/repo/.worktrees/parent"),
        SessionSpawnDirectory(path="/repo-linked-checkout"),
    ],
)
async def test_start_session_in_the_current_checkout_runs_where_the_caller_does(
    tmp_path: Path, checkout: SessionSpawnCheckout
) -> None:
    spawner = _FakeSpawner()

    def origin(_session_id: str) -> SessionSpawnOrigin:
        return SessionSpawnOrigin(
            checkout=checkout, settings=_PARENT_SETTINGS, models=_MODELS
        )

    started = await _executor(tmp_path, session_spawner=spawner, session_origin=origin)(
        _start_session(
            "start", prompt="Fix it", placement="current_checkout", link="attached"
        )
    )

    assert isinstance(started, RustToolSucceededEvent)
    [request] = spawner.requests
    assert request.checkout == checkout


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("asked", "sent"),
    [
        # Another model at its own default level: the parent's may not exist.
        ({"model": "claude-opus-5"}, ("claude-opus-5", None)),
        (
            {"model": "claude-opus-5", "reasoning_effort": "max"},
            ("claude-opus-5", "max"),
        ),
        # The parent's model keeps the parent's level unless told otherwise.
        ({"model": "medium"}, ("medium", "low")),
        ({"reasoning_effort": "high"}, ("medium", "high")),
    ],
)
async def test_start_session_runs_on_the_model_the_user_asked_for(
    tmp_path: Path, asked: dict[str, JsonValue], sent: tuple[str, str | None]
) -> None:
    spawner = _FakeSpawner()

    started = await _executor(tmp_path, session_spawner=spawner)(
        _start_session(
            "start", prompt="Fix it", placement="new_worktree", link="attached", **asked
        )
    )

    assert isinstance(started, RustToolSucceededEvent)
    [request] = spawner.requests
    assert (request.model, request.reasoning_effort) == sent
    assert request.approval_policy == _PARENT_SETTINGS.approval_policy


@pytest.mark.asyncio
async def test_start_session_takes_a_catalog_alias_for_its_model(
    tmp_path: Path,
) -> None:
    spawner = _FakeSpawner()

    def origin(_session_id: str) -> SessionSpawnOrigin:
        return SessionSpawnOrigin(
            checkout=SessionSpawnManagedWorktree(path="/repo/.worktrees/parent"),
            settings=_PARENT_SETTINGS,
            models=_MODELS,
            model_names={"opus-old": "claude-opus-5"},
        )

    started = await _executor(tmp_path, session_spawner=spawner, session_origin=origin)(
        _start_session(
            "start",
            prompt="Fix it",
            placement="new_worktree",
            link="attached",
            model="opus-old",
            reasoning_effort="max",
        )
    )

    assert isinstance(started, RustToolSucceededEvent)
    [request] = spawner.requests
    assert (request.model, request.reasoning_effort) == ("claude-opus-5", "max")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("asked", "reason"),
    [
        ({"model": "opus"}, "Pick one of: medium, claude-opus-5"),
        (
            {"model": "claude-opus-5", "reasoning_effort": "high"},
            "Pick one of: off, max",
        ),
        ({"reasoning_effort": "max"}, "Pick one of: low, high"),
        # The policy is always the parent's: a started session cannot widen it.
        ({"approval_policy": "auto-approve"}, ""),
    ],
)
async def test_start_session_refuses_a_setting_the_host_does_not_offer(
    tmp_path: Path, asked: dict[str, JsonValue], reason: str
) -> None:
    spawner = _FakeSpawner()

    rejected = await _executor(tmp_path, session_spawner=spawner)(
        _start_session(
            "start", prompt="Fix it", placement="new_worktree", link="attached", **asked
        )
    )

    assert isinstance(rejected, RustToolFailedEvent)
    assert reason in rejected.result.error.message
    assert spawner.requests == []


@pytest.mark.asyncio
async def test_start_session_without_a_spawner_is_a_correctable_tool_failure(
    tmp_path: Path,
) -> None:
    rejected = await _executor(tmp_path)(
        _start_session(
            "start", prompt="Fix it", placement="current_checkout", link="attached"
        )
    )

    assert isinstance(rejected, RustToolFailedEvent)
    assert "not available" in rejected.result.error.message


class _Turn:
    """Counts the sessions a turn starts, as the adapter does."""

    def __init__(
        self, *, started_by: str | None = None, starts: int = 0, subagent: bool = False
    ) -> None:
        self.started_by = started_by
        self.starts = starts
        self.subagent = subagent

    def origin(
        self, hops: int, pace_hops: Callable[[], Awaitable[None]] | None = None
    ) -> SessionSpawnOrigin:
        parent = _parent_in_a_managed_worktree("session-1")
        return SessionSpawnOrigin(
            checkout=parent.checkout,
            settings=parent.settings,
            hops=hops,
            started_by=self.started_by,
            subagent=self.subagent,
            turn_starts=self.starts,
            count_turn_start=self.count,
            pace_hops=pace_hops,
        )

    def count(self, delta: int = 1) -> None:
        self.starts += delta


async def _start_from(
    tmp_path: Path,
    spawner: _FakeSpawner,
    turn: _Turn,
    hops: int = 0,
    pace_hops: Callable[[], Awaitable[None]] | None = None,
) -> RustEvent:
    return await _executor(
        tmp_path,
        session_spawner=spawner,
        session_origin=lambda _id: turn.origin(hops, pace_hops),
    )(
        _start_session(
            "start", prompt="Fix it", placement="current_checkout", link="attached"
        )
    )


@pytest.mark.asyncio
async def test_a_session_another_one_started_cannot_start_sessions(
    tmp_path: Path,
) -> None:
    """*Prepare*: A session the user started, and one another session started.
    *Do*: Call start_session from each.
    *Assert*: The user's session starts one; the other fails back to the model
    with a reason the client can read, without reaching the client.
    """
    spawner = _FakeSpawner()

    allowed = await _start_from(tmp_path, spawner, _Turn())
    refused = await _start_from(tmp_path, spawner, _Turn(started_by="parent-1"))

    assert isinstance(allowed, RustToolSucceededEvent)
    assert isinstance(refused, RustToolFailedEvent)
    assert "Do the task here" in refused.result.error.message
    assert refused.result.error.details == {"reason": "session_depth"}
    assert len(spawner.requests) == 1


@pytest.mark.asyncio
async def test_a_subagent_cannot_start_sessions(tmp_path: Path) -> None:
    """*Prepare*: A session the user started, and a subagent it spawned.
    *Do*: Call start_session from each.
    *Assert*: The session starts one; the subagent's fails back to the model
    with a reason the client can read, without reaching the client.
    """
    spawner = _FakeSpawner()

    allowed = await _start_from(tmp_path, spawner, _Turn())
    refused = await _start_from(tmp_path, spawner, _Turn(subagent=True))

    assert isinstance(allowed, RustToolSucceededEvent)
    assert isinstance(refused, RustToolFailedEvent)
    assert "A subagent cannot start sessions" in refused.result.error.message
    assert refused.result.error.details == {"reason": "session_depth"}
    assert len(spawner.requests) == 1

    nested = await _start_from(
        tmp_path, spawner, _Turn(subagent=True, started_by="parent-1")
    )

    assert isinstance(nested, RustToolFailedEvent)
    assert "A subagent cannot start sessions" in nested.result.error.message
    assert nested.result.error.details == {"reason": "session_depth"}
    assert len(spawner.requests) == 1


@pytest.mark.asyncio
async def test_a_turn_starts_no_more_sessions_than_the_cap(tmp_path: Path) -> None:
    """*Prepare*: A turn one start short of the cap, whose client takes a
        while to create each session.
    *Do*: Call start_session twice at once.
    *Assert*: The first counts before it reaches the client, so the second is
    refused at the cap with a reason the client can read.
    """
    release = asyncio.Event()

    async def slow(params: SessionSpawnParams) -> SessionSpawnResponse:
        await release.wait()
        return SessionSpawnResponse(session_id="spawned-1", title=params.title)

    spawner = _FakeSpawner(slow)
    turn = _Turn(starts=MAX_TURN_STARTED_SESSIONS - 1)
    first = asyncio.ensure_future(_start_from(tmp_path, spawner, turn))
    await asyncio.sleep(0.05)
    second = await _start_from(tmp_path, spawner, turn)
    release.set()

    assert isinstance(await first, RustToolSucceededEvent)
    assert isinstance(second, RustToolFailedEvent)
    assert "Do the rest of the work here" in second.result.error.message
    assert second.result.error.details == {"reason": "started_sessions"}
    assert len(spawner.requests) == 1


@pytest.mark.asyncio
async def test_a_start_the_client_refuses_does_not_count_against_the_turn(
    tmp_path: Path,
) -> None:
    """*Prepare*: A turn at its last start.
    *Do*: The client refuses one start, then accepts the next.
    *Assert*: The refused start gave its slot back, so the next one goes out.
    """
    answers = iter(["refuse", "accept"])

    async def answer(params: SessionSpawnParams) -> SessionSpawnResponse:
        if next(answers) == "refuse":
            raise SessionSpawnError("Could not check whether sessions may start.")
        return SessionSpawnResponse(session_id="spawned-1", title=params.title)

    spawner = _FakeSpawner(answer)
    turn = _Turn(starts=MAX_TURN_STARTED_SESSIONS - 1)

    refused = await _start_from(tmp_path, spawner, turn)
    started = await _start_from(tmp_path, spawner, turn)

    assert isinstance(refused, RustToolFailedEvent)
    assert isinstance(started, RustToolSucceededEvent)
    assert turn.starts == MAX_TURN_STARTED_SESSIONS


@pytest.mark.asyncio
async def test_a_failure_carries_only_a_session_limit_as_its_reason(
    tmp_path: Path,
) -> None:
    """An OSError such as ``URLError`` has a ``reason`` of its own, which is no
    session limit for a client to read.
    """

    async def unreachable(_params: SessionSpawnParams) -> SessionSpawnResponse:
        raise URLError("no route to host")

    failed = await _start_from(tmp_path, _FakeSpawner(unreachable), _Turn())

    assert isinstance(failed, RustToolFailedEvent)
    assert failed.result.error.details is None


@pytest.mark.asyncio
async def test_a_started_session_carries_one_hop_more_than_its_starter(
    tmp_path: Path,
) -> None:
    """*Prepare*: A session in a turn another session's message started, and
    one at the hop cap whose turn arrived 5 s ago.
    *Do*: Call start_session from each.
    *Assert*: The first hands the new session one hop more; the one at the
    cap waits out the rest of the pace and starts it with the cap, so a
    chain of starts is paced, never refused and never past the cap.
    """
    time = FakeHopTime()
    pacer = time.pacer()
    pacer.arrived(MAX_SESSION_HOPS)
    time.now += 5
    spawner = _FakeSpawner()

    allowed = await _start_from(tmp_path, spawner, _Turn(), hops=2)
    paced = await _start_from(
        tmp_path, spawner, _Turn(), hops=MAX_SESSION_HOPS, pace_hops=pacer.wait
    )

    assert isinstance(allowed, RustToolSucceededEvent)
    assert isinstance(paced, RustToolSucceededEvent)
    assert [request.hops for request in spawner.requests] == [3, MAX_SESSION_HOPS]
    assert time.sleeps == [HOP_PACE_SECONDS - 5]


@pytest.mark.asyncio
async def test_starts_made_at_the_hop_cap_share_one_wait_and_respect_the_turn_cap(
    tmp_path: Path,
) -> None:
    """One slot short of the turn cap, three starts at the hop cap wait for the
    pace together; the turn cap is decided after the wait.
    """
    time = FakeHopTime()
    turn = _Turn(starts=MAX_TURN_STARTED_SESSIONS - 1)
    pacer = time.pacer()
    pacer.arrived(MAX_SESSION_HOPS)
    started = time.now
    spawner = _FakeSpawner()

    results = await asyncio.gather(
        *(
            _start_from(
                tmp_path, spawner, turn, hops=MAX_SESSION_HOPS, pace_hops=pacer.wait
            )
            for _ in range(3)
        )
    )

    refused = [r for r in results if isinstance(r, RustToolFailedEvent)]
    assert len(spawner.requests) == 1 and len(refused) == 2
    assert [r.result.error.details for r in refused] == [
        {"reason": "started_sessions"}
    ] * 2
    assert time.now - started == HOP_PACE_SECONDS
    assert turn.starts == MAX_TURN_STARTED_SESSIONS


@pytest.mark.asyncio
async def test_a_client_refusal_reaches_the_model(tmp_path: Path) -> None:
    async def refuse(_params: SessionSpawnParams) -> SessionSpawnResponse:
        raise SessionSpawnError("The project is not linked on this computer")

    execute = _executor(tmp_path, session_spawner=_FakeSpawner(refuse))
    rejected = await execute(
        _start_session(
            "start",
            prompt="Fix it",
            title="Fix",
            placement="current_checkout",
            link="attached",
        )
    )

    assert isinstance(rejected, RustToolFailedEvent)
    assert "not linked on this computer" in rejected.result.error.message


@pytest.mark.asyncio
async def test_an_invalid_placement_fails_without_asking_the_client(
    tmp_path: Path,
) -> None:
    spawner = _FakeSpawner()
    execute = _executor(tmp_path, session_spawner=spawner)

    rejected = await execute(
        _start_session(
            "start",
            prompt="Fix it",
            title="Fix",
            placement="somewhere_else",
            link="attached",
        )
    )

    assert isinstance(rejected, RustToolFailedEvent)
    assert spawner.requests == []


@pytest.mark.asyncio
async def test_a_start_without_a_link_fails_without_asking_the_client(
    tmp_path: Path,
) -> None:
    spawner = _FakeSpawner()
    execute = _executor(tmp_path, session_spawner=spawner)

    rejected = await execute(
        _start_session("start", prompt="Fix it", placement="new_worktree")
    )

    assert isinstance(rejected, RustToolFailedEvent)
    assert "\nlink\n  Field required [type=missing" in rejected.result.error.message
    assert spawner.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("link", "attached"), [("attached", True), ("detached", False)]
)
async def test_the_link_decides_whether_the_client_attaches_the_session(
    tmp_path: Path, link: str, attached: bool
) -> None:
    spawner = _FakeSpawner()
    execute = _executor(tmp_path, "parent-session", session_spawner=spawner)

    started = await execute(
        _start_session("start", prompt="Fix it", placement="new_worktree", link=link)
    )

    assert isinstance(started, RustToolSucceededEvent)
    [request] = spawner.requests
    assert request.attached is attached
    # Either way, the caller is the one that started it.
    assert request.parent_session_id == "parent-session"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "message"),
    [
        (
            "/code/p/spawned-1",
            "Started [Fix](/code/p/spawned-1). It is a session of its own: its "
            "final message will not come back here.",
        ),
        (
            None,
            'Started "Fix". It is a session of its own: its final message will '
            "not come back here.",
        ),
    ],
)
async def test_a_detached_start_says_the_session_will_not_report_back(
    tmp_path: Path, url: str | None, message: str
) -> None:
    async def answer(_params: SessionSpawnParams) -> SessionSpawnResponse:
        return SessionSpawnResponse(session_id="spawned-1", url=url)

    execute = _executor(tmp_path, session_spawner=_FakeSpawner(answer))
    started = await execute(
        _start_session(
            "start",
            prompt="Fix it",
            title="Fix",
            placement="new_worktree",
            link="detached",
        )
    )

    assert isinstance(started, RustToolSucceededEvent)
    assert isinstance(started.result.structured_content, dict)
    assert started.result.structured_content["message"] == message


@pytest.mark.asyncio
async def test_a_spawn_the_client_never_answers_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("vibe.app_server._session_spawn.SPAWN_TIMEOUT_SECONDS", 0.01)

    async def never(_params: SessionSpawnParams) -> SessionSpawnResponse:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    execute = _executor(tmp_path, session_spawner=_FakeSpawner(never))
    rejected = await execute(
        _start_session(
            "start",
            prompt="Fix it",
            title="Fix",
            placement="new_worktree",
            link="attached",
        )
    )

    assert isinstance(rejected, RustToolFailedEvent)
    assert "may or may not have started" in rejected.result.error.message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("permission", "decision"), [(None, "ask"), ("always", "allow"), ("never", "deny")]
)
async def test_start_session_asks_for_approval_by_default(
    tmp_path: Path, permission: str | None, decision: str
) -> None:
    config = build_test_vibe_config(
        tools={}
        if permission is None
        else {START_SESSION_TOOL_NAME: {"permission": permission}}
    )
    orchestrator = FakeConfigOrchestrator(config)
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=tmp_path,
        harness_files=HarnessFilesManager().for_session(tmp_path),
        permission_getter=store.get_tool_permission,
    )
    resolver = UnifiedPermissionResolver(manager, store, orchestrator)
    resolver.provided_names.register(VIBE_TOOL_GROUP, VIBE_PROVIDED_TOOL_NAMES)

    assert START_SESSION_TOOL_NAME not in VIBE_PROVIDED_TOOL_MODES
    outcome = await resolver.resolve(
        f"{VIBE_TOOL_GROUP}.{START_SESSION_TOOL_NAME}",
        {"prompt": "Fix it", "placement": "new_worktree", "link": "attached"},
    )
    assert outcome.decision == decision


@pytest.mark.asyncio
async def test_start_session_names_the_session_by_its_title_and_link(
    tmp_path: Path,
) -> None:
    async def linked(params: SessionSpawnParams) -> SessionSpawnResponse:
        # The client may not manage to set the title; the requested one stands.
        return SessionSpawnResponse(session_id="spawned-1", url="/code/p/spawned-1")

    execute = _executor(tmp_path, session_spawner=_FakeSpawner(linked))
    started = await execute(
        _start_session(
            "start",
            prompt="Review #64565",
            title="Review",
            placement="new_worktree",
            link="attached",
        )
    )

    assert isinstance(started, RustToolSucceededEvent)
    assert started.result.structured_content == {
        "session_id": "spawned-1",
        "title": "Review",
        "url": "/code/p/spawned-1",
        "message": "Started [Review](/code/p/spawned-1)",
    }


@pytest.mark.asyncio
async def test_start_session_names_the_session_by_the_servers_id(
    tmp_path: Path,
) -> None:
    """The id the session tools take, which the server answers itself."""

    async def hosted(params: SessionSpawnParams) -> SessionSpawnResponse:
        return SessionSpawnResponse(session_id="app-server-1")

    execute = _executor(tmp_path, session_spawner=_FakeSpawner(hosted))
    started = await execute(
        _start_session(
            "start", prompt="Fix it", placement="new_worktree", link="attached"
        )
    )

    assert isinstance(started, RustToolSucceededEvent)
    assert isinstance(started.result.structured_content, dict)
    assert started.result.structured_content["session_id"] == "app-server-1"


@pytest.mark.asyncio
async def test_a_title_with_brackets_keeps_the_link_whole(tmp_path: Path) -> None:
    async def linked(_params: SessionSpawnParams) -> SessionSpawnResponse:
        return SessionSpawnResponse(session_id="spawned-1", url="/code/p/spawned-1")

    execute = _executor(tmp_path, session_spawner=_FakeSpawner(linked))
    started = await execute(
        _start_session(
            "start",
            prompt="Fix it",
            title="Fix [auth] retry",
            placement="new_worktree",
            link="attached",
        )
    )

    assert isinstance(started, RustToolSucceededEvent)
    assert started.result.structured_content == {
        "session_id": "spawned-1",
        "title": "Fix [auth] retry",
        "url": "/code/p/spawned-1",
        "message": r"Started [Fix \[auth\] retry](/code/p/spawned-1)",
    }


@pytest.mark.asyncio
async def test_an_unnamed_session_is_left_to_name_itself(tmp_path: Path) -> None:
    async def untitled(_params: SessionSpawnParams) -> SessionSpawnResponse:
        return SessionSpawnResponse(session_id="spawned-1", url="/code/p/spawned-1")

    spawner = _FakeSpawner(untitled)
    execute = _executor(tmp_path, session_spawner=spawner)

    started = await execute(
        _start_session(
            "start", prompt="Fix it", placement="new_worktree", link="attached"
        )
    )

    assert isinstance(started, RustToolSucceededEvent)
    assert spawner.requests[0].title is None
    assert started.result.structured_content == {
        "session_id": "spawned-1",
        "title": None,
        "url": "/code/p/spawned-1",
        "message": "Started [the new session](/code/p/spawned-1)",
    }


@pytest.mark.asyncio
async def test_running_the_same_call_again_asks_for_the_same_session(
    tmp_path: Path,
) -> None:
    spawner = _FakeSpawner()
    execute = _executor(tmp_path, "parent-session", session_spawner=spawner)

    for action_id in ("start-1", "start-1", "start-2"):
        await execute(
            _start_session(
                action_id, prompt="Fix it", placement="new_worktree", link="attached"
            )
        )

    first, replayed, other = (request.idempotency_key for request in spawner.requests)
    assert first == replayed
    assert other != first


class _AllowingClassifier:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def classify(
        self, request: RiskClassificationRequest
    ) -> RiskClassificationResult:
        self.calls.append(request.tool_name)
        return RiskClassificationResult(
            verdict=ClassificationVerdict.ALLOW,
            tier=ClassificationTier.FAST,
            reason="scoped brief",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "provided_tool_mode", "classified", "prompted"),
    [
        (START_SESSION_TOOL_NAME, "classify", True, False),
        ("send_to_session", "classify", True, False),
        (START_SESSION_TOOL_NAME, "ask", False, True),
        ("send_to_session", "ask", False, True),
        ("archive_sessions", "classify", False, True),
    ],
)
async def test_smart_approve_classifies_starting_and_messaging_sessions(
    tmp_path: Path,
    tool_name: str,
    provided_tool_mode: str,
    classified: bool,
    prompted: bool,
) -> None:
    """Smart approve asks its classifier about a session start or message,
    where the other policies ask the user; archiving still asks the user.
    """
    config = build_test_vibe_config(tools={})
    orchestrator = FakeConfigOrchestrator(config)
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=tmp_path,
        harness_files=HarnessFilesManager().for_session(tmp_path),
        permission_getter=store.get_tool_permission,
    )
    resolver = UnifiedPermissionResolver(manager, store, orchestrator)
    resolver.provided_names.register(VIBE_TOOL_GROUP, VIBE_PROVIDED_TOOL_NAMES)
    classifier = _AllowingClassifier()
    prompts: list[str] = []
    ran: list[str] = []

    async def request_approval(action, _reason, _required, **_options):
        prompts.append(action.call.tool_name)
        return ApprovalGrant.ONCE

    async def execute_tool(action):
        ran.append(action.call.tool_name)
        return RustToolFailedEvent(
            action_id=action.action_id,
            call_id=action.call_id,
            result=RustToolFailureResult(
                error=RustProtocolError(
                    code="stub", message="ran", retryable=False, details=None
                )
            ),
        )

    execute = build_local_action_executor(
        LocalRuntimeAdapterConfig.at(
            tmp_path,
            credentials=StaticProviderCredentials("test-key"),
            permission_resolver=resolver.resolve,
            provided_tool_mode=provided_tool_mode,
        ),
        request_approval=request_approval,
        provided_tool_executor=execute_tool,
        classifier_factory=lambda _config: classifier,
        provided_tool_modes={VIBE_TOOL_GROUP: VIBE_PROVIDED_TOOL_MODES},
    )

    await execute(
        RustProvidedToolCallAction(
            action_id="a1",
            turn_id="turn-1",
            call_id="call-a1",
            call=RustProvidedToolCall(
                group_name=VIBE_TOOL_GROUP,
                tool_name=tool_name,
                arguments={"prompt": "Fix the flaky test in tests/x.py"},
            ),
        )
    )

    assert (bool(classifier.calls), bool(prompts), ran) == (
        classified,
        prompted,
        [tool_name],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_operation", [False, True], ids=["created", "rejected"])
async def test_cron_telemetry_failure_preserves_original_operation_result(
    tmp_path: Path, fail_operation: bool, caplog: pytest.LogCaptureFixture
) -> None:
    store = UnifiedScheduledLoops(tmp_path / "loops.json", persistent=lambda: True)
    observed: list[ToolOutcome] = []

    async def resolve(_session_id: str) -> UnifiedScheduledLoops:
        return store

    def throwing_callback(
        _session_id: str, _operation: str, outcome: ToolOutcome
    ) -> None:
        observed.append(outcome)
        raise RuntimeError("telemetry unavailable")

    execute = provided_tool_executor_factory(
        VibeProvidedTools().runner_factory(
            tmp_path,
            max_todos=lambda: 10,
            scheduled_loops=resolve,
            session_hosts=NO_SESSION_HOSTS,
            cron_finished=throwing_callback,
        )
    )("session-1")
    result = await execute(
        _cron(
            "create",
            action="schedule",
            interval_seconds=60,
            prompt="/invalid" if fail_operation else "Check CI",
        )
    )
    [outcome] = observed
    if fail_operation:
        assert isinstance(outcome, ToolFailed)
        assert outcome.code == "tool_failed"
        assert "Prompt cannot start" in outcome.message
        assert isinstance(result, RustToolFailedEvent)
        assert result.result.error.message == outcome.message
        assert await store.list() == []
    else:
        assert isinstance(outcome, ToolSucceeded)
        assert isinstance(result, RustToolSucceededEvent)
        [created] = await store.list()
        assert created.prompt == "Check CI"
        restored = UnifiedScheduledLoops(
            tmp_path / "loops.json", persistent=lambda: True
        )
        await restored.restore()
        assert await restored.list() == [created]
    assert "Failed to send schedule telemetry" in caplog.text


@pytest.mark.asyncio
async def test_cron_telemetry_ignores_other_tools(tmp_path: Path) -> None:
    """*Prepare*: A runner that reports cron telemetry.
    *Do*: Run a tool other than cron.
    *Assert*: No cron telemetry is reported.
    """
    # Prepare
    reported: list[tuple[str, str, ToolOutcome]] = []
    execute = provided_tool_executor_factory(
        VibeProvidedTools().runner_factory(
            tmp_path,
            max_todos=lambda: 10,
            session_hosts=NO_SESSION_HOSTS,
            cron_finished=lambda *report: reported.append(report),
        )
    )("session-1")

    # Do
    result = await execute(_call("todo", tool_name=TODO_TOOL_NAME, action="read"))

    # Assert
    assert isinstance(result, RustToolSucceededEvent)
    assert reported == []
