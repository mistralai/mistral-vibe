"""PR auto-fix, the same on a local and on a target Session.

Vibe Desktop lists a Session's subscriptions, turns auto-fix on for its pull
request, and then a failed check wakes the Session with a Turn of its own. Each
test runs once per runtime, with the same model script, and checks what the
client sees.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
import respx

from tests.app_server.backend_contract.conftest import (
    connect_backend_contract_client,
    read_session,
    until_idle,
)
from vibe.app_server import (
    _pull_request_cache as cache_module,
    _unified_subscriptions as subscriptions_module,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._pull_request_cache import CachedPullRequest, pull_request_cache
from vibe.app_server._runtime_host import stored_runtime_type
from vibe.app_server._target_session_transport import TargetSessionApiTransport
from vibe.app_server._wake_entry import wake_turns_since_user
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import PublicMessageEntry
from vibe.app_server.protocol import (
    ClientCapabilities,
    HistoryEntryAddedParams,
    Notification,
    SessionOptions,
    SessionStartParams,
    SessionStartResponse,
    SubscriptionsListParams,
    SubscriptionsListResponse,
    SubscriptionsSetParams,
    SubscriptionsSetResponse,
    TurnEnqueueParams,
)
from vibe.core.git.forge_sync import (
    ForgeSyncError,
    PullRequestActivity,
    PullRequestSnapshot,
)
from vibe.core.session.artifacts import ChecksSummary, CheckStatus
from vibe.core.telemetry.types import LaunchContext

pytestmark = [
    pytest.mark.one_path,
    pytest.mark.usefixtures("backend_contract_persistent_config"),
]

_OPT_IN = "VIBE_EXPERIMENTAL_TARGET_RUNTIME"
PR_URL = "https://github.com/o/r/pull/7"
EXTERNAL_KEY = "github.com/o/r/pull/7"


@pytest.fixture(params=["local", "target"])
def runtime(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """The runtime the test's Session starts on."""
    if request.param == "target":
        monkeypatch.setenv(_OPT_IN, "true")
    else:
        monkeypatch.delenv(_OPT_IN, raising=False)
    return request.param


@pytest.fixture(autouse=True)
def _auto_fix_on_without_a_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIBE_ENABLE_PR_MONITORING", "true")
    monkeypatch.setenv("VIBE_EXPERIMENTAL_ENABLE_PR_AUTO_FIX", "true")

    def fail(*_args: object, **_kwargs: object) -> None:
        raise ForgeSyncError("no provider fetch in tests")

    monkeypatch.setattr(cache_module, "find_cli_binary", lambda name: name)
    monkeypatch.setattr(cache_module, "read_github_checks", fail)
    monkeypatch.setattr(cache_module, "read_github_pull_requests", fail)
    monkeypatch.setattr(subscriptions_module, "_checkout_matches", lambda *_args: True)

    async def every_pull_request(
        watched: list[tuple[str, Any]], *_args: object
    ) -> list[str]:
        return list(subscriptions_module.pull_request_routing_keys(watched))

    monkeypatch.setattr(subscriptions_module, "auto_fixable_keys", every_pull_request)


@pytest_asyncio.fixture
async def desktop(
    runtime: str, target_model: respx.Route, process_services: ProcessServices
) -> AsyncIterator[AppServerClient]:
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        yield client
    finally:
        await client.close()


def _failed_check(read_at: str) -> CachedPullRequest:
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


async def _announced_event(events: AsyncIterator[object]) -> HistoryEntryAddedParams:
    """The ``history/entryAdded`` of a message the Session wrote to itself."""
    async with asyncio.timeout(10):
        while True:
            message = await anext(events)
            if not (
                isinstance(message, Notification)
                and message.method == "history/entryAdded"
            ):
                continue
            added = HistoryEntryAddedParams.model_validate(message.params)
            if (
                isinstance(added.entry, PublicMessageEntry)
                and added.entry.user_display_content is not None
            ):
                return added


async def _history(
    client: AppServerClient, session_id: str
) -> list[PublicMessageEntry]:
    return [
        entry
        for entry in (await read_session(client, session_id)).state.history or []
        if isinstance(entry, PublicMessageEntry)
    ]


async def _until_woken(
    client: AppServerClient, session_id: str
) -> list[PublicMessageEntry]:
    """The history once a message with a display of its own got its answer."""
    async with asyncio.timeout(10):
        while True:
            history = await _history(client, session_id)
            marked = [
                index
                for index, entry in enumerate(history)
                if entry.user_display_content is not None
            ]
            if (
                marked
                and history[-1].role == "assistant"
                and marked[0] < len(history) - 1
            ):
                return history
            await asyncio.sleep(0.02)


def _model_saw(model: respx.Route, text: str) -> bool:
    return any(
        text in json.dumps(json.loads(call.request.content)["messages"])
        for call in model.calls
        if call.request.url.path.endswith("/chat/completions")
    )


@pytest_asyncio.fixture
async def session_with_pull_request(
    desktop: AppServerClient,
    runtime: str,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    opened_backends: list[Any],
) -> str:
    """A saved Session whose first Turn opened a pull request."""
    target_model.mock(
        side_effect=lambda _request: backend_contract_mistral_response("done")
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    session = SessionStartResponse.model_validate(
        await desktop.request(
            "session/start",
            SessionStartParams.model_validate({
                "agentConfig": {"cwd": str(workspace), "autoApprove": True}
            }),
        )
    ).state.session
    await desktop.request(
        "session/turn/enqueue",
        TurnEnqueueParams.model_validate({
            "sessionId": session.id,
            "idempotencyKey": "start-1",
            "entries": [
                {
                    "role": "user",
                    "entryId": "start-1",
                    "content": [{"type": "text", "text": "Open the PR"}],
                }
            ],
        }),
    )
    await until_idle(desktop, session.id)
    adapter = opened_backends[-1]
    adapter._launch_context = LaunchContext(
        agent_entrypoint="desktop",
        agent_version="0",
        client_name="vibe_desktop",
        client_version="0",
    )
    await adapter._announce_created_artifacts(
        await adapter._artifact_service.on_shell_effect(
            "gh pr create --title 'Fix login'", f"{PR_URL}\n", "", "completed"
        )
    )
    assert await stored_runtime_type(Path(adapter._session_dir())) == runtime
    return session.id


async def _list(client: AppServerClient, session_id: str) -> SubscriptionsListResponse:
    return SubscriptionsListResponse.model_validate(
        await client.request(
            "subscriptions/list", SubscriptionsListParams(session_id=session_id)
        )
    )


@pytest.mark.asyncio
async def test_desktop_offers_auto_fix_and_turns_it_on_for_the_pull_request(
    desktop: AppServerClient, session_with_pull_request: str
) -> None:
    """*Prepare*: Vibe Desktop with PR monitoring and auto-fix on, and a Session
        whose first Turn opened a pull request.
    *Do*: List the Session's subscriptions, then turn auto-fix on for its PR.
    *Assert*: Auto-fix is offered for the PR, and the PR's subscription is on.
    """
    # Do
    listed = await _list(desktop, session_with_pull_request)
    set_ = SubscriptionsSetResponse.model_validate(
        await desktop.request(
            "subscriptions/set",
            SubscriptionsSetParams(
                session_id=session_with_pull_request,
                external_key=EXTERNAL_KEY,
                enabled=True,
            ),
        )
    )

    # Assert
    assert listed.available is True
    assert listed.auto_fixable == [EXTERNAL_KEY]
    assert (set_.subscription.external_key, set_.subscription.enabled) == (
        EXTERNAL_KEY,
        True,
    )


@pytest.mark.asyncio
async def test_a_failed_check_wakes_the_session_with_a_turn_of_its_own(
    desktop: AppServerClient,
    session_with_pull_request: str,
    target_model: respx.Route,
    opened_backends: list[Any],
    runtime: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: Auto-fix on for the PR of a Session that is idle.
    *Do*: The PR's read reports a failed required check, then the same read
        again, as the next refresh does.
    *Assert*: The Session starts one Turn on its own. The client is told live and
        finds in the history the event as a message written by the harness,
        marked with the subscription event display; the model read the failed
        check; the Turn counts against the wake-ups auto-fix may spend until
        the user writes again; the second read starts nothing. On a target
        Session the Turn starts from context alone.
    """
    # Prepare
    context_starts: list[object] = []
    send_context_turn = TargetSessionApiTransport.send_context_turn

    async def recorded(self: Any, params: Any) -> Any:
        context_starts.append(params)
        return await send_context_turn(self, params)

    monkeypatch.setattr(TargetSessionApiTransport, "send_context_turn", recorded)
    session_id = session_with_pull_request
    await desktop.request(
        "subscriptions/set",
        SubscriptionsSetParams(
            session_id=session_id, external_key=EXTERNAL_KEY, enabled=True
        ),
    )
    events = desktop.incoming()
    try:
        # Do
        pull_request_cache()._store(
            _failed_check("2026-11-03T10:00:00+00:00"), local=True
        )
        announced = await _announced_event(events)
        history = await _until_woken(desktop, session_id)
        pull_request_cache()._store(
            _failed_check("2026-11-03T10:01:00+00:00"), local=True
        )
        await asyncio.sleep(0.5)
    finally:
        await events.aclose()
    unread_wakes, _ = await opened_backends[-1]._recent_user_messages(50)

    # Assert
    [entry] = [e for e in history if e.user_display_content is not None]
    assert (entry.source, entry.role) == ("harness", "user")
    assert entry.user_display_content is not None
    assert entry.user_display_content.content[0]["type"] == "vibe.subscription_event"
    assert entry.text.splitlines()[0] == "A CI check failed"
    assert isinstance(announced.entry, PublicMessageEntry)
    assert (announced.entry.id, announced.entry.source) == (entry.id, "harness")
    assert _model_saw(target_model, "A CI check failed")
    assert wake_turns_since_user(unread_wakes) == (1, True)
    assert len(await _history(desktop, session_id)) == len(history)
    assert len(context_starts) == (1 if runtime == "target" else 0)


@pytest.mark.asyncio
async def test_a_checkout_that_does_not_match_wakes_the_session_to_ask_for_it(
    desktop: AppServerClient,
    session_with_pull_request: str,
    opened_backends: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: Auto-fix on for the PR of an idle Session whose checkout is not
        the PR's branch.
    *Do*: The PR's read reports a failed required check.
    *Assert*: The Session wakes to ask for the checkout, as a message written by
        the harness with the checkout mismatch display, and the Turn counts
        against the wake-ups auto-fix may spend until the user writes again.
    """
    # Prepare
    monkeypatch.setattr(subscriptions_module, "_checkout_matches", lambda *_args: False)
    monkeypatch.setattr(
        subscriptions_module, "_move_advice", lambda *_a, **_k: "Advice"
    )
    session_id = session_with_pull_request
    await desktop.request(
        "subscriptions/set",
        SubscriptionsSetParams(
            session_id=session_id, external_key=EXTERNAL_KEY, enabled=True
        ),
    )

    # Do
    pull_request_cache()._store(_failed_check("2026-11-03T10:00:00+00:00"), local=True)
    history = await _until_woken(desktop, session_id)
    wakes, _ = await opened_backends[-1]._recent_user_messages(50)

    # Assert
    [entry] = [e for e in history if e.user_display_content is not None]
    assert (entry.source, entry.role) == ("harness", "user")
    assert entry.user_display_content is not None
    assert entry.user_display_content.content[0]["eventKind"] == (
        "pull_request.checkout_mismatch"
    )
    assert entry.text.splitlines()[0].startswith("Auto-fix for ")
    assert wake_turns_since_user(wakes) == (1, True)


@pytest.mark.asyncio
async def test_a_read_after_auto_fix_was_turned_off_starts_nothing(
    desktop: AppServerClient, session_with_pull_request: str, target_model: respx.Route
) -> None:
    """*Prepare*: Auto-fix turned on, then off, for the PR of an idle Session.
    *Do*: The PR's read reports a failed required check.
    *Assert*: No Turn starts and the model never reads the event.
    """
    # Prepare
    session_id = session_with_pull_request
    for enabled in (True, False):
        await desktop.request(
            "subscriptions/set",
            SubscriptionsSetParams(
                session_id=session_id, external_key=EXTERNAL_KEY, enabled=enabled
            ),
        )
    # Do
    pull_request_cache()._store(_failed_check("2026-11-03T10:00:00+00:00"), local=True)
    await asyncio.sleep(1.0)

    # Assert
    assert [e.role for e in await _history(desktop, session_id)] == [
        "user",
        "assistant",
    ]
    assert not _model_saw(target_model, "A CI check failed")
