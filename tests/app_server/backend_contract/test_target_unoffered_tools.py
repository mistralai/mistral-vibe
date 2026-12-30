"""A target Session tells the user which tools a local Session offers and it lacks."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
import tomllib
from typing import Any

import httpx
import pytest
import respx
import tomli_w

from mistralai_vibe_local_harness.protocol import (
    RustProvidedToolDefinition,
    RustToolGroupDefinition,
)
from tests.app_server.backend_contract.conftest import (
    connect_backend_contract_client,
    stop_session,
    until_idle,
)
from vibe.app_server import _runtime, _runtime_host_port
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import UNOFFERED_TOOLS_NOTICE, unoffered_tools_issues
from vibe.app_server._runtime_host_port import (
    TARGET_CONTEXT_CAPABILITIES,
    RuntimeContextCapabilities,
)
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import TextContentBlock
from vibe.app_server.protocol import (
    AgentConfig,
    ClientCapabilities,
    RuntimeReadParams,
    RuntimeReadResponse,
    SessionOptions,
    SessionResumeParams,
    SessionStartParams,
    SessionStartResponse,
    TurnStartParams,
)

pytestmark = pytest.mark.one_path

_ALL_MOVES = ClientCapabilities(
    callback_kinds=["approval"], agent_worktrees=True, agent_projects=True
)
_LACKING = (
    "This session runs on the target runtime, which does not offer these tools "
    "yet: compact_context."
)


@pytest.fixture
def lacking_compaction(monkeypatch: pytest.MonkeyPatch) -> None:
    """A target runtime that lacks ``compact_context``, as one lacking a tool."""
    monkeypatch.setattr(
        _runtime_host_port,
        "TARGET_CONTEXT_CAPABILITIES",
        replace(TARGET_CONTEXT_CAPABILITIES, agent_compaction=False),
    )


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    folder = tmp_path / "workspace"
    folder.mkdir()
    return folder


@asynccontextmanager
async def _client(
    process_services: ProcessServices, capabilities: ClientCapabilities
) -> AsyncIterator[AppServerClient]:
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=capabilities,
        process_services=process_services,
    )
    try:
        yield client
    finally:
        await client.close()


async def _start(client: AppServerClient, workspace: Path, **agent_config: Any) -> str:
    started = SessionStartResponse.model_validate(
        await client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(cwd=str(workspace), **agent_config)
            ),
        )
    )
    return started.state.session.id


async def _notices(client: AppServerClient, session_id: str) -> list[str]:
    runtime = RuntimeReadResponse.model_validate(
        await client.request("runtime/read", RuntimeReadParams(session_id=session_id))
    ).runtime
    return [
        issue.message
        for issue in runtime.issues
        if issue.message.startswith(UNOFFERED_TOOLS_NOTICE)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("opt_in", "expected"), [("false", []), ("true", [_LACKING])])
async def test_a_session_tells_which_tools_its_runtime_does_not_offer(
    opt_in: str,
    expected: list[str],
    monkeypatch: pytest.MonkeyPatch,
    target_model: respx.Route,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    workspace: Path,
    lacking_compaction: None,
) -> None:
    # Prepare
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", opt_in)

    # Do
    async with _client(process_services, _ALL_MOVES) as client:
        session_id = await _start(client, workspace)

        # Assert
        assert await _notices(client, session_id) == expected


@pytest.mark.asyncio
async def test_a_target_session_lists_only_the_tools_a_local_session_would_offer(
    monkeypatch: pytest.MonkeyPatch,
    target_model: respx.Route,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    workspace: Path,
) -> None:
    # Prepare
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")

    # Do: a target Session offers every tool a local one does
    async with _client(
        process_services, ClientCapabilities(callback_kinds=["approval"])
    ) as client:
        session_id = await _start(client, workspace)

        # Assert
        assert await _notices(client, session_id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("opt_in", ["false", "true"])
async def test_a_headless_run_that_turns_off_cron_lacks_nothing_on_either_runtime(
    opt_in: str,
    monkeypatch: pytest.MonkeyPatch,
    target_model: respx.Route,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    workspace: Path,
) -> None:
    # Prepare: the agent config `vibe -p` sends
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", opt_in)

    # Do
    async with _client(
        process_services, ClientCapabilities(callback_kinds=["approval"])
    ) as client:
        session_id = await _start(
            client,
            workspace,
            headless=True,
            disabled_tools=["ask_user_question", "cron"],
        )

        # Assert
        assert await _notices(client, session_id) == []


@pytest.mark.asyncio
async def test_a_tool_the_config_turns_off_is_not_listed(
    monkeypatch: pytest.MonkeyPatch,
    config_dir: Path,
    target_model: respx.Route,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    workspace: Path,
    lacking_compaction: None,
) -> None:
    # Prepare
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["disabled_tools"] = ["cron", "list_projects"]
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")

    # Do
    async with _client(process_services, _ALL_MOVES) as client:
        session_id = await _start(client, workspace)

        # Assert
        assert await _notices(client, session_id) == [_LACKING]


@pytest.mark.asyncio
async def test_a_resumed_target_session_tells_again(
    monkeypatch: pytest.MonkeyPatch,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    workspace: Path,
    lacking_compaction: None,
) -> None:
    # Prepare
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    async with _client(process_services, _ALL_MOVES) as first:
        session_id = await _start(first, workspace)
        await first.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id, message=[TextContentBlock(text="hi")]
            ),
        )
        await until_idle(first, session_id)
        await stop_session(first, session_id)

    # Do
    async with _client(process_services, _ALL_MOVES) as second:
        await second.request(
            "session/resume", SessionResumeParams(session_id=session_id)
        )

        # Assert
        assert await _notices(second, session_id) == [_LACKING]


@pytest.mark.asyncio
async def test_the_notice_is_gone_once_the_target_runtime_lacks_nothing(
    monkeypatch: pytest.MonkeyPatch,
    target_model: respx.Route,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    workspace: Path,
) -> None:
    # Prepare
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")
    monkeypatch.setattr(
        _runtime_host_port,
        "TARGET_CONTEXT_CAPABILITIES",
        RuntimeContextCapabilities(plugins=False, core_preflight=False),
    )

    # Do
    async with _client(process_services, _ALL_MOVES) as client:
        session_id = await _start(client, workspace)

        # Assert
        assert await _notices(client, session_id) == []


class _Builds:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.groups = 0
        self.spawners = 0
        real_groups = _runtime.vibe_tool_groups
        real_spawners = _runtime.spawn_models

        def groups(*args: Any, **kwargs: Any) -> object:
            self.groups += 1
            return real_groups(*args, **kwargs)

        def spawners(*args: Any, **kwargs: Any) -> object:
            self.spawners += 1
            return real_spawners(*args, **kwargs)

        monkeypatch.setattr(_runtime, "vibe_tool_groups", groups)
        monkeypatch.setattr(_runtime, "spawn_models", spawners)

    def builds(self) -> tuple[int, int]:
        return self.groups, self.spawners


_SPAWNING = ClientCapabilities(
    callback_kinds=["approval"],
    agent_worktrees=True,
    agent_projects=True,
    session_spawn=True,
)


async def _start_counting(
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
    workspace: Path,
    opt_in: str,
) -> tuple[int, int]:
    """The tool-group and spawn-model builds of one Session start on the runtime
    ``opt_in`` selects.

    A start derives its config more than once, so the counts compare a
    target start against a local one rather than pinning an absolute number.
    """
    builds = _Builds(monkeypatch)
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", opt_in)
    async with _client(process_services, _SPAWNING) as client:
        await _start(client, workspace)
    return builds.builds()


@pytest.mark.asyncio
async def test_a_target_session_builds_its_spawn_models_as_often_as_a_local_one(
    monkeypatch: pytest.MonkeyPatch,
    target_model: respx.Route,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    workspace: Path,
) -> None:
    # Do: a target Session builds its own tool groups and a local Session's,
    # to compare them
    _, local_spawners = await _start_counting(
        process_services, monkeypatch, workspace, "false"
    )
    _, target_spawners = await _start_counting(
        process_services, monkeypatch, workspace, "true"
    )

    # Assert: a target Session builds its spawn models no more often than a
    # local one; the local compile's tool-catalogue derivation, which a
    # target Session skips, built them once more on the local side.
    assert 0 < target_spawners <= local_spawners


@pytest.mark.asyncio
async def test_a_target_profile_that_declares_no_tool_groups_builds_none_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
    target_model: respx.Route,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    workspace: Path,
) -> None:
    # Prepare
    monkeypatch.setattr(
        _runtime_host_port,
        "TARGET_CONTEXT_CAPABILITIES",
        replace(TARGET_CONTEXT_CAPABILITIES, declared_tool_groups=False),
    )

    # Do
    local_groups, _ = await _start_counting(
        process_services, monkeypatch, workspace, "false"
    )
    target_groups, _ = await _start_counting(
        process_services, monkeypatch, workspace, "true"
    )

    # Assert: a target Session builds no tool groups of its own; the local
    # Session's are built for the comparison, and its compile's tool-catalogue
    # derivation built them once more.
    assert target_groups < local_groups


def _group(*names: str) -> RustToolGroupDefinition:
    return RustToolGroupDefinition(
        name="vibe",
        description="",
        tools=[
            RustProvidedToolDefinition(
                name=name,
                description="",
                input_schema={},
                output_schema={},
                exposure="direct",
            )
            for name in names
        ],
    )


def test_only_the_tools_the_session_leaves_out_are_listed_in_the_local_order() -> None:
    issues = unoffered_tools_issues(
        [_group("todo", "cron"), _group("enter_worktree")], [_group("todo")]
    )

    assert [issue.message for issue in issues] == [
        f"{UNOFFERED_TOOLS_NOTICE}cron, enter_worktree."
    ]


def test_no_notice_when_the_session_offers_every_tool_a_local_one_does() -> None:
    assert unoffered_tools_issues([_group("todo")], [_group("todo", "extra")]) == []
