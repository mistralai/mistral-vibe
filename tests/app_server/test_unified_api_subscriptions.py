"""PR auto-fix through a real adapter and Harness: a subscribed PR's failed
check wakes the session once, with a model faked at the completion boundary.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from pathlib import Path
from typing import Any, cast

import pytest

from mistralai_vibe_local_harness.protocol import (
    RustCompletionResult,
    RustCompletionResultPart,
    RustCompletionResultToolCallPart,
    RustCompletionSucceededEvent,
    RustTextContentBlock,
    RustTokenUsage,
)
from mistralai_vibe_local_harness.vibe import _local_actions
from tests.app_server._session_api_harness import api_adapter
from tests.stubs.app_server import FakeSessionBackendServices
from vibe.app_server import _unified_subscriptions as subscriptions_module
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._pull_request_cache import CachedPullRequest, pull_request_cache
from vibe.app_server._session_subscriptions import (
    SUBSCRIPTIONS_FILE,
    read_stored_subscriptions,
)
from vibe.app_server._subscription_index import subscription_index
from vibe.app_server._wake_entry import wake_turns_since_user
from vibe.app_server.events import HistoryEntryAdded, TurnCompleted, TurnStarted
from vibe.app_server.models import PublicMessageEntry, TextContentBlock
from vibe.app_server.protocol import (
    PeerSessionArchived,
    SessionOptions,
    SessionPeerArchiveParams,
    SessionPeerArchiveResponse,
    SessionPeerListParams,
    SessionPeerListResponse,
    SubscriptionsSetParams,
    SubscriptionsUpdatedParams,
    TurnStartParams,
)
from vibe.core.git.forge_sync import (
    ForgeSyncError,
    PullRequestActivity,
    PullRequestSnapshot,
)
from vibe.core.session.artifacts import (
    ChecksSummary,
    CheckStatus,
    GitHubPullRequestDetails,
)
from vibe.core.telemetry.types import LaunchContext

PR_URL = "https://github.com/o/r/pull/7"
EXTERNAL_KEY = "github.com/o/r/pull/7"
COMMAND = f"gh() {{ echo {PR_URL}; }}; gh pr create --title 'Fix login'"


class _Model:
    """Creates the PR on the first turn, then answers each later call; keeps
    what each call was given.
    """

    def __init__(self) -> None:
        self.inputs: list[str] = []

    async def execute_completion(
        self, action: Any, messages: Any, _tools: Any, _config: Any, **_kwargs: Any
    ) -> RustCompletionSucceededEvent:
        self.inputs.append(str(messages))
        creates_pr = len(self.inputs) == 1
        parts: list[RustCompletionResultPart] = (
            [
                RustCompletionResultToolCallPart(
                    id="0123456789abcdef",
                    name="bash",
                    arguments_json=json.dumps({"command": COMMAND}),
                )
            ]
            if creates_pr
            else [RustTextContentBlock(text="done")]
        )
        return RustCompletionSucceededEvent(
            action_id=action.action_id,
            result=RustCompletionResult(
                parts=parts,
                finish_reason="tool_call" if creates_pr else "stop",
                usage=RustTokenUsage(input_tokens=1, output_tokens=1, total_tokens=2),
            ),
        )


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> _Model:
    fake = _Model()
    monkeypatch.setattr(_local_actions, "execute_completion", fake.execute_completion)
    return fake


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    from vibe.app_server import _pull_request_cache as cache_module

    monkeypatch.setenv("VIBE_EXPERIMENTAL_ENABLE_PR_AUTO_FIX", "true")

    def fail(*_args: object, **_kwargs: object) -> None:
        raise ForgeSyncError("no provider fetch in tests")

    monkeypatch.setattr(cache_module, "find_cli_binary", lambda name: name)
    monkeypatch.setattr(cache_module, "read_github_checks", fail)
    monkeypatch.setattr(cache_module, "read_github_pull_requests", fail)
    # The checkout guard has its own test; the session's tmp folder is no
    # checkout of the PR.
    monkeypatch.setattr(subscriptions_module, "_checkout_matches", lambda *_args: True)

    async def every_pull_request(
        watched: list[tuple[str, Any]], *_args: object
    ) -> list[str]:
        return list(subscriptions_module.pull_request_routing_keys(watched))

    # So is which PRs auto-fix can take; nothing here reads the PR yet.
    monkeypatch.setattr(subscriptions_module, "auto_fixable_keys", every_pull_request)


def _read(read_at: str) -> CachedPullRequest:
    return CachedPullRequest(
        external_key=EXTERNAL_KEY,
        snapshot=PullRequestSnapshot(
            state="open",
            title="Fix login",
            source_branch="fix/login",
            target_branch="main",
            author="pierre",
            checks=ChecksSummary(
                state="fail",
                checked_at=read_at,
                checks=[CheckStatus(name="lint", status="fail", url="")],
            ),
            merge_status="mergeable",
            activity=PullRequestActivity(head_sha="abc123"),
        ),
        read_at=read_at,
        full_read_at=read_at,
    )


async def _next_turn_end(events: Any) -> None:
    await _events_until_turn_end(events)


async def _events_until_turn_end(events: Any) -> list[Any]:
    seen: list[Any] = []
    async with asyncio.timeout(5):
        async for backend_event in events:
            seen.append(backend_event)
            if isinstance(backend_event.event, TurnCompleted):
                return seen
    return seen


async def _events_for(events: Any, *, seconds: float) -> list[Any]:
    seen: list[Any] = []
    try:
        async with asyncio.timeout(seconds):
            async for backend_event in events:
                seen.append(backend_event)
    except TimeoutError:
        pass
    return seen


@pytest.mark.asyncio
async def test_a_failed_check_wakes_the_session_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model: _Model,
    process_services: ProcessServices,
    telemetry_events: list[dict[str, Any]],
) -> None:
    """*Prepare*: PR monitoring and auto-fix on, a real adapter on the Session
        API path whose first turn created a PR, and auto-fix turned on for it.
    *Do*: Store a read of that PR with a failed required check, then the same
        read again, as the next refresh does.
    *Assert*: The session wakes once on its own: the model gets the event,
        the history shows it as a subscription event entry, the client hears
        auto-fix is on, the second read starts nothing, and analytics count
        one detected event and one triggered turn.
    """
    # Prepare
    monkeypatch.setenv("VIBE_ENABLE_PR_MONITORING", "true")
    services = FakeSessionBackendServices()
    options = SessionOptions(cwd=str(tmp_path), auto_approve=True)
    async with api_adapter(
        tmp_path, options=options, process_services=process_services
    ) as harness:
        adapter = harness.adapter
        adapter._services = services
        adapter._launch_context = LaunchContext(
            agent_entrypoint="desktop",
            agent_version="0",
            client_name="vibe_desktop",
            client_version="0",
        )
        await adapter.start_turn(
            TurnStartParams(
                session_id=adapter.session_id,
                message=[TextContentBlock(text="Open the PR")],
            )
        )
        await _next_turn_end(harness.events)
        await adapter.set_subscription(
            SubscriptionsSetParams(
                session_id=adapter.session_id, external_key=EXTERNAL_KEY, enabled=True
            )
        )
        calls_before_event = len(model.inputs)

        # Do
        pull_request_cache()._store(_read("2026-11-03T10:00:00+00:00"), local=True)
        woken = await _events_until_turn_end(harness.events)
        calls_after_wake = len(model.inputs)
        pull_request_cache()._store(_read("2026-11-03T10:01:00+00:00"), local=True)
        for task in list(adapter._subscription_tasks):
            await task
        after_second_read = await _events_for(harness.events, seconds=1.0)
        budget_read, _ = await adapter._recent_user_messages(50)

    # Assert
    assert wake_turns_since_user(budget_read) == (1, True)
    assert calls_after_wake == calls_before_event + 1
    assert "A CI check failed" in model.inputs[-1]
    assert len(model.inputs) == calls_after_wake
    added = [
        event.event.entry
        for event in woken
        if isinstance(event.event, HistoryEntryAdded)
        and isinstance(event.event.entry, PublicMessageEntry)
        and event.event.entry.user_display_content is not None
    ]
    assert len(added) == 1
    assert added[0].source == "harness"
    marker = added[0].user_display_content
    assert marker is not None
    assert marker.content[0]["type"] == "vibe.subscription_event"
    first_block = added[0].content[0]
    assert isinstance(first_block, TextContentBlock)
    assert first_block.text.splitlines()[0] == "A CI check failed"
    assert [type(event.event) for event in woken].count(TurnStarted) == 1
    assert not any(
        isinstance(event.event, TurnStarted | HistoryEntryAdded)
        for event in after_second_read
    )
    updates = [
        params
        for method, params in services.notifications
        if method == "subscriptions/updated"
    ]
    assert updates
    assert isinstance(updates[-1], SubscriptionsUpdatedParams)
    assert updates[-1].subscriptions[0].enabled is True
    auto_fix = [
        (event["event_name"], event["properties"]["session_id"])
        for event in telemetry_events
        if event["event_name"].startswith("vibe.auto_fix.")
    ]
    assert auto_fix == [
        ("vibe.auto_fix.detected", adapter.session_id),
        ("vibe.auto_fix.triggered", adapter.session_id),
    ]


@pytest.mark.asyncio
async def test_auto_fix_turned_on_before_the_first_turn_is_saved_and_claimed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model: _Model,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: PR monitoring and auto-fix on, and a new, not yet saved
        session that already knows its branch's PR.
    *Do*: Turn auto-fix on for the PR, then send the first message.
    *Assert*: The first turn saves the session with auto-fix on, and the
        session owns the PR in the subscription index.
    """
    # Prepare
    monkeypatch.setenv("VIBE_ENABLE_PR_MONITORING", "true")
    options = SessionOptions(cwd=str(tmp_path), auto_approve=True)
    async with api_adapter(
        tmp_path, options=options, process_services=process_services
    ) as harness:
        adapter = harness.adapter
        adapter._launch_context = LaunchContext(
            agent_entrypoint="desktop",
            agent_version="0",
            client_name="vibe_desktop",
            client_version="0",
        )
        details = GitHubPullRequestDetails(
            repo_host="github.com",
            repo_owner="o",
            repo_name="r",
            pull_request_number=7,
            source_branch="fix/login",
            target_branch="main",
            author="pierre",
            state="open",
            provider_created_at=None,
            provider_updated_at=None,
            provider_closed_at=None,
            provider_merged_at=None,
            merge_commit_sha=None,
        )
        monkeypatch.setattr(
            adapter._artifact_service, "watched", lambda: [(EXTERNAL_KEY, details)]
        )
        was_ephemeral = adapter._session.ephemeral

        # Do
        await adapter.set_subscription(
            SubscriptionsSetParams(
                session_id=adapter.session_id, external_key=EXTERNAL_KEY, enabled=True
            )
        )
        await adapter.start_turn(
            TurnStartParams(
                session_id=adapter.session_id,
                message=[TextContentBlock(text="Fix the login page")],
            )
        )
        await _next_turn_end(harness.events)
        session_dir = adapter._session_dir()

    # Assert
    assert was_ephemeral
    [stored] = read_stored_subscriptions(session_dir / SUBSCRIPTIONS_FILE)
    assert (stored.external_key, stored.enabled) == (EXTERNAL_KEY, True)
    assert await subscription_index().owners() == {EXTERNAL_KEY: adapter.session_id}


class _Peers:
    def __init__(self) -> None:
        self.archives: list[SessionPeerArchiveParams] = []

    async def list_peer_sessions(
        self, params: SessionPeerListParams
    ) -> SessionPeerListResponse:
        return SessionPeerListResponse(sessions=[])

    async def archive_peer_sessions(
        self, params: SessionPeerArchiveParams
    ) -> SessionPeerArchiveResponse:
        self.archives.append(params)
        return SessionPeerArchiveResponse(
            archived=[
                PeerSessionArchived(session_id=session_id)
                for session_id in params.session_ids
            ]
        )


def _merged(read_at: str) -> CachedPullRequest:
    read = _read(read_at)
    return read.model_copy(update={"snapshot": replace(read.snapshot, state="merged")})


@pytest.mark.asyncio
async def test_a_checked_pr_that_merges_archives_its_idle_session_through_the_runner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model: _Model,
    process_services: ProcessServices,
) -> None:
    monkeypatch.setenv("VIBE_ENABLE_PR_MONITORING", "true")
    peers = _Peers()
    options = SessionOptions(cwd=str(tmp_path), auto_approve=True)
    async with api_adapter(
        tmp_path, options=options, process_services=process_services
    ) as harness:
        adapter = harness.adapter
        adapter._services = FakeSessionBackendServices()
        adapter._context = replace(adapter._context, session_peers=cast(Any, peers))
        adapter._launch_context = LaunchContext(
            agent_entrypoint="desktop",
            agent_version="0",
            client_name="vibe_desktop",
            client_version="0",
        )
        await adapter.start_turn(
            TurnStartParams(
                session_id=adapter.session_id,
                message=[TextContentBlock(text="Open the PR")],
            )
        )
        await _next_turn_end(harness.events)
        await adapter.set_subscription(
            SubscriptionsSetParams(
                session_id=adapter.session_id,
                external_key=EXTERNAL_KEY,
                archive_on_merge=True,
            )
        )
        session_dir = adapter._session_dir()

        pull_request_cache()._store(_merged("2026-11-03T10:00:00+00:00"), local=True)
        # The decision may land in a task the read starts while another runs.
        while adapter._subscription_tasks:
            await asyncio.gather(*adapter._subscription_tasks)
    assert [
        (archive.session_ids, archive.include_started_sessions)
        for archive in peers.archives
    ] == [([adapter.session_id], True)]
    [stored] = read_stored_subscriptions(session_dir / SUBSCRIPTIONS_FILE)
    assert stored.archive_on_merge is not None
    assert stored.archive_on_merge.pull_request_state == "merged"
