"""PR/MR artifacts the adapter detects in shell output arriving on the Session API stream."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, cast

import pytest

from mistralai_vibe_local_harness.protocol import (
    RustCompletionFinishReason,
    RustCompletionResult,
    RustCompletionResultPart,
    RustCompletionResultToolCallPart,
    RustCompletionSucceededEvent,
    RustTextContentBlock,
    RustTokenUsage,
)
from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    HistoryEntryAddedEvent,
    HistoryEntryCompletedEvent,
    ToolCallHistoryEntry,
    ToolResultHistoryEntry,
)
from mistralai_vibe_local_harness.vibe import _local_actions
from tests.app_server._session_api_harness import (
    StreamBatches,
    api_adapter,
    forwarding,
    publish,
    until,
)
from tests.app_server.test_unified_api_telemetry import _bash_call
from tests.stubs.app_server import FakeSessionBackendServices
from tests.stubs.subagent_programs import spawn_only
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.events import TurnCompleted
from vibe.app_server.models import TextContentBlock
from vibe.app_server.protocol import (
    ArtifactCreatedParams,
    PageRequest,
    SessionOptions,
    SessionReadParams,
    TurnStartParams,
)
from vibe.core.git.forge_sync import ForgeSyncError

PR_URL = "https://github.com/mistralai/vibe/pull/123"
# A shell function stands in for the gh CLI, so the command runs for real and
# prints the URL without reaching GitHub.
COMMAND = f"gh() {{ echo {PR_URL}; }}; gh pr create --title 'Fix login'"


@pytest.fixture
def model_creates_a_pr(monkeypatch: pytest.MonkeyPatch) -> None:
    """A model that runs ``COMMAND`` with the bash tool, then answers."""
    calls = 0

    async def execute_completion(
        action: Any, _messages: Any, _tools: Any, _config: Any, **_kwargs: Any
    ) -> RustCompletionSucceededEvent:
        nonlocal calls
        calls += 1
        parts: list[RustCompletionResultPart] = (
            [
                RustCompletionResultToolCallPart(
                    id="0123456789abcdef",
                    name="bash",
                    arguments_json=json.dumps({"command": COMMAND}),
                )
            ]
            if calls == 1
            else [RustTextContentBlock(text="done")]
        )
        return RustCompletionSucceededEvent(
            action_id=action.action_id,
            result=RustCompletionResult(
                parts=parts,
                finish_reason="tool_call" if calls == 1 else "stop",
                usage=RustTokenUsage(input_tokens=1, output_tokens=1, total_tokens=2),
            ),
        )

    monkeypatch.setattr(_local_actions, "execute_completion", execute_completion)


@pytest.fixture(autouse=True)
def _no_provider_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail every provider read, so the artifact keeps its detected data."""
    from vibe.app_server import _pull_request_cache as cache_module

    def fail(*_args: object, **_kwargs: object) -> None:
        raise ForgeSyncError("no provider fetch in tests")

    monkeypatch.setattr(cache_module, "find_cli_binary", lambda name: name)
    monkeypatch.setattr(cache_module, "read_github_checks", fail)
    monkeypatch.setattr(cache_module, "read_github_pull_requests", fail)


@pytest.mark.asyncio
async def test_a_pr_created_by_a_shell_command_is_announced_to_the_client(
    tmp_path: Path, model_creates_a_pr: None, process_services: ProcessServices
) -> None:
    """*Prepare*: PR monitoring left at its default (on), a real adapter on the
        Session API path with a recording client, and a model whose bash call
        prints a PR URL after ``gh pr create``.
    *Do*: Run the Turn and read the stream until it completes.
    *Assert*: The client receives one ``artifacts/created`` for that PR.
    """
    # Prepare
    services = FakeSessionBackendServices()
    options = SessionOptions(cwd=str(tmp_path), auto_approve=True)
    async with api_adapter(
        tmp_path, options=options, process_services=process_services
    ) as harness:
        adapter = harness.adapter
        adapter._services = services

        # Do
        await adapter.start_turn(
            TurnStartParams(
                session_id=adapter.session_id,
                message=[TextContentBlock(text="Open the PR")],
            )
        )
        async with asyncio.timeout(10):
            async for backend_event in harness.events:
                if isinstance(backend_event.event, TurnCompleted):
                    break

    # Assert
    created = [
        params
        for method, params in services.notifications
        if method == "artifacts/created"
    ]
    assert len(created) == 1
    assert isinstance(created[0], ArtifactCreatedParams)
    assert created[0].session_id == adapter.session_id
    assert created[0].artifact.external_url == PR_URL


@pytest.mark.asyncio
async def test_a_pr_created_while_no_client_is_attached_is_recorded_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A real adapter on the Session API path with a recording
        client service, whose only subscription has ended.
    *Do*: Apply a root batch carrying a finished ``gh pr create``, then
        subscribe again and apply an update of the same entry.
    *Assert*: The PR is recorded and announced once, from the batch applied
        while no client was attached, and the effect is inspected only then.
    """
    # Prepare
    services = FakeSessionBackendServices()
    options = SessionOptions(cwd=str(tmp_path), auto_approve=True)
    call, result = _bash_call(
        "detached-pr", "gh pr create --title 'Fix login'", f"{PR_URL}\n", returncode=0
    )
    async with api_adapter(
        tmp_path, options=options, process_services=process_services
    ) as harness:
        adapter = harness.adapter
        adapter._services = services
        inspected: list[str] = []
        on_shell_effect = adapter._artifact_service.on_shell_effect

        async def inspect(command: str, *args: Any, **kwargs: Any) -> Any:
            inspected.append(command)
            return await on_shell_effect(command, *args, **kwargs)

        monkeypatch.setattr(adapter._artifact_service, "on_shell_effect", inspect)
        api = adapter._api_path
        assert api is not None
        async with forwarding(harness):
            pass
        await until(lambda: not api._has_client_consumers())
        batches = StreamBatches(adapter.session_id)

        # Do
        await publish(
            adapter,
            batches.batch(
                HistoryEntryAddedEvent(entry=call), HistoryEntryAddedEvent(entry=result)
            ),
        )
        recorded = [a.external_url for a in adapter._artifact_service.list_artifacts()]
        subscription = await adapter.subscribe(
            SessionReadParams(
                session_id=adapter.session_id, history=PageRequest(limit=100)
            )
        )
        try:
            await publish(
                adapter,
                batches.batch(
                    HistoryEntryCompletedEvent(
                        entry=result.model_copy(update={"updated_at": 3})
                    )
                ),
            )
        finally:
            await cast(Any, subscription.events).aclose()

    # Assert
    assert recorded == [PR_URL]
    assert inspected == ["gh pr create --title 'Fix login'"]
    created = [
        params
        for method, params in services.notifications
        if method == "artifacts/created"
    ]
    assert len(created) == 1
    assert isinstance(created[0], ArtifactCreatedParams)
    assert created[0].session_id == adapter.session_id
    assert created[0].artifact.external_url == PR_URL
    assert [a.external_url for a in adapter._artifact_service.list_artifacts()] == [
        PR_URL
    ]


class _RootSpawnsAWorkerThatCreatesAPr:
    """The root spawns subagent "worker", whose bash call runs ``COMMAND``."""

    def __init__(self) -> None:
        self.root_calls = 0
        self.child_calls = 0
        self.child_done = asyncio.Event()

    async def __call__(
        self, action: Any, _messages: Any, _tools: Any, _config: Any, **_kwargs: Any
    ) -> RustCompletionSucceededEvent:
        if action.turn_id is not None and action.turn_id.startswith("child-"):
            self.child_calls += 1
            if self.child_calls > 1:
                self.child_done.set()
                return _answer(action, [RustTextContentBlock(text="PR opened")])
            bash = RustCompletionResultToolCallPart(
                id="0123456789abcdef",
                name="bash",
                arguments_json=json.dumps({"command": COMMAND}),
            )
            return _answer(action, [bash], finish_reason="tool_call")
        self.root_calls += 1
        if self.root_calls > 1:
            await self.child_done.wait()
            return _answer(action, [RustTextContentBlock(text="done")])
        spawn = RustCompletionResultToolCallPart(
            id="program-1",
            name="run_typescript",
            arguments_json=json.dumps({"code": spawn_only("worker", "Open the PR")}),
        )
        return _answer(action, [spawn], finish_reason="tool_call")


def _answer(
    action: Any,
    parts: list[RustCompletionResultPart],
    *,
    finish_reason: RustCompletionFinishReason = "stop",
) -> RustCompletionSucceededEvent:
    return RustCompletionSucceededEvent(
        action_id=action.action_id,
        result=RustCompletionResult(
            parts=parts,
            finish_reason=finish_reason,
            usage=RustTokenUsage(input_tokens=1, output_tokens=1, total_tokens=2),
        ),
    )


@pytest.mark.asyncio
async def test_a_pr_a_subagent_creates_is_announced_on_the_root_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: PR monitoring at its default (on), a real adapter on the
        Session API path with a recording client, and a root model that
        spawns a subagent whose bash call prints a PR URL after
        ``gh pr create``.
    *Do*: Run the root Turn and read the stream until it completes.
    *Assert*: The client receives one ``artifacts/created`` for that PR, on
        the root session, and the root lists it.
    """
    # Prepare
    monkeypatch.setattr(
        _local_actions, "execute_completion", _RootSpawnsAWorkerThatCreatesAPr()
    )
    services = FakeSessionBackendServices()
    options = SessionOptions(cwd=str(tmp_path), auto_approve=True)
    async with api_adapter(
        tmp_path, options=options, process_services=process_services
    ) as harness:
        adapter = harness.adapter
        adapter._services = services

        # Do
        await adapter.start_turn(
            TurnStartParams(
                session_id=adapter.session_id,
                message=[TextContentBlock(text="Delegate the PR")],
            )
        )
        async with asyncio.timeout(15):
            async for backend_event in harness.events:
                if (
                    isinstance(backend_event.event, TurnCompleted)
                    and backend_event.session_id == adapter.session_id
                ):
                    break

        listed = adapter._artifact_service.list_artifacts()

    # Assert
    created = [
        params
        for method, params in services.notifications
        if method == "artifacts/created"
    ]
    assert len(created) == 1
    assert isinstance(created[0], ArtifactCreatedParams)
    assert created[0].session_id == adapter.session_id
    assert created[0].artifact.external_url == PR_URL
    assert [artifact.external_url for artifact in listed] == [PR_URL]


def _connector_pr_call(call_id: str) -> list[Any]:
    # github-mcp-server (pkg/github/pullrequests.go, CreatePullRequest), which
    # connector_github_app runs, answers {"id", "url"} as its text content.
    output_text = json.dumps({"id": "5645630404", "url": PR_URL})
    detail: dict[str, Any] = {
        "kind": "tool",
        "toolName": "connector_github_app.create_pull_request",
        "input": {
            "owner": "mistralai",
            "repo": "vibe",
            "base": "main",
            "head": "fix/login",
            "title": "Fix login",
        },
        "display": {"summary": "Create a pull request", "statusText": "Run"},
    }
    output: dict[str, Any] = {
        "type": "success",
        "content": [{"type": "text", "text": output_text}],
    }
    common: dict[str, Any] = {
        "turn_id": "turn-root",
        "created_at": 1,
        "updated_at": 2,
        "tool_call_id": call_id,
        "generation_status": "complete",
        "name": "connector_github_app.create_pull_request",
    }
    return [
        ToolCallHistoryEntry(
            id=f"effect-{call_id}:call",
            index=0,
            tool_kind="connector",
            arguments=detail["input"],
            **common,
        ),
        ToolResultHistoryEntry(
            id=f"effect-{call_id}:result",
            index=1,
            result=output,
            annotations={
                "vibe.effect": {
                    "detail": detail,
                    "state": {
                        "status": "completed",
                        "outputText": output_text,
                        "durationMs": 1,
                        "display": {"success": True, "message": "Ran"},
                        "output": output,
                    },
                    "title": "connector_github_app.create_pull_request",
                }
            },
            **common,
        ),
    ]


@pytest.mark.asyncio
async def test_a_pr_created_by_a_connector_tool_is_announced_to_the_client(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    services = FakeSessionBackendServices()
    options = SessionOptions(cwd=str(tmp_path), auto_approve=True)
    call, result = _connector_pr_call("connector-pr")
    async with api_adapter(
        tmp_path, options=options, process_services=process_services
    ) as harness:
        adapter = harness.adapter
        adapter._services = services
        batches = StreamBatches(adapter.session_id)

        await publish(
            adapter,
            batches.batch(
                HistoryEntryAddedEvent(entry=call), HistoryEntryAddedEvent(entry=result)
            ),
        )

    created = [
        params
        for method, params in services.notifications
        if method == "artifacts/created"
    ]
    assert len(created) == 1
    assert isinstance(created[0], ArtifactCreatedParams)
    assert created[0].artifact.external_url == PR_URL
