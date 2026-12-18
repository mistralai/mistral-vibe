"""Session events the app server announces itself (an artifact, a folder or
worktree change, a worktree failure) take the next ID of the session's own
sequence, so a client's watermark covers them like every other event.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import contextlib
from contextlib import asynccontextmanager
import json
from pathlib import Path
from typing import Any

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
from tests.app_server.test_interrupted_session_listing import _persist_sessions
from tests.stubs.process_services import (
    FakeModelCatalogServer,
    FakeOrgConfigServer,
    fake_process_services,
)
from vibe.app_server._connection_protocol import ClientCapabilities, ClientInfo
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess, create_harness_server
from vibe.app_server._session_api_path import (
    _events_left,
    _not_queued_for,
    _SubscriberQueue,
)
from vibe.app_server._session_backend_port import SessionBackendEvent
from vibe.app_server._time import now_ms
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
)
from vibe.app_server.client import AppServerClient, AppServerConnectionClosed
from vibe.app_server.events import ArtifactUpdated
from vibe.app_server.models import (
    JsonPatchOperation,
    PublicSessionState,
    validate_history_entry,
)
from vibe.app_server.protocol import (
    ArtifactCreatedParams,
    ArtifactDismissedParams,
    ArtifactUpdatedParams,
    HistoryEntryAddedParams,
    Notification,
    PublicSessionArtifact,
    SessionUpdatedParams,
)
from vibe.app_server.server import AppServer
from vibe.app_server.transport import memory_transport_pair
from vibe.core.git.forge_sync import ForgeSyncError

_WAIT_S = 10
PR_URL = "https://github.com/mistralai/vibe/pull/123"
# A shell function stands in for the gh CLI, so the command runs for real and
# prints the URL without reaching GitHub.
_CREATE_PR = f"gh() {{ echo {PR_URL}; }}; gh pr create --title 'Fix login'"


def _answer(parts: list[RustCompletionResultPart], action: Any) -> Any:
    return RustCompletionSucceededEvent(
        action_id=action.action_id,
        result=RustCompletionResult(
            parts=parts,
            finish_reason="tool_call"
            if any(isinstance(part, RustCompletionResultToolCallPart) for part in parts)
            else "stop",
            usage=RustTokenUsage(input_tokens=1, output_tokens=1, total_tokens=2),
        ),
    )


@pytest.fixture
def model_creates_a_pr(monkeypatch: pytest.MonkeyPatch) -> None:
    """The first model call runs ``_CREATE_PR`` with the bash tool."""
    calls = 0

    async def execute_completion(action: Any, *_args: Any, **_kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            call = RustCompletionResultToolCallPart(
                id="0123456789abcdef",
                name="bash",
                arguments_json=json.dumps({"command": _CREATE_PR}),
            )
            return _answer([call], action)
        return _answer([RustTextContentBlock(text="done")], action)

    monkeypatch.setattr(_local_actions, "execute_completion", execute_completion)


@pytest.fixture(autouse=True, params=["true", "false"], ids=["session_api", "direct"])
def _both_paths(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each path numbers the session's events on its own: run both."""
    monkeypatch.setenv("VIBE_EXPERIMENTAL_LOCAL_RUNTIME_SESSION_API", request.param)


@pytest.fixture(autouse=True)
def _no_provider_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail every provider read, so an artifact keeps its detected data."""
    from vibe.app_server import _pull_request_cache as cache_module

    def fail(*_args: object, **_kwargs: object) -> None:
        raise ForgeSyncError("no provider fetch in tests")

    monkeypatch.setattr(cache_module, "find_cli_binary", lambda name: name)
    monkeypatch.setattr(cache_module, "read_github_checks", fail)
    monkeypatch.setattr(cache_module, "read_github_pull_requests", fail)


class _Connection:
    def __init__(self, server: AppServer, client: AppServerClient) -> None:
        self.server = server
        self.client = client
        self.notifications: list[Notification] = []
        self._reader: asyncio.Task[None] | None = None

    def record(self) -> None:
        async def read() -> None:
            async for message in self.client.incoming():
                if isinstance(message, Notification):
                    self.notifications.append(message)

        self._reader = asyncio.create_task(read())

    async def until(self, method: str, count: int = 1) -> None:
        async with asyncio.timeout(_WAIT_S):
            while len(self.of(method)) < count:
                await asyncio.sleep(0.01)

    def of(self, method: str) -> list[dict[str, Any]]:
        return [
            notification.params
            for notification in self.notifications
            if notification.method == method and isinstance(notification.params, dict)
        ]

    def numbered(self, session_id: str) -> list[tuple[str, int]]:
        """The session's numbered events, in the order they arrived."""
        numbered: list[tuple[str, int]] = []
        for notification in self.notifications:
            params = notification.params
            if not isinstance(params, dict) or params.get("sessionId") != session_id:
                continue
            event_id = params.get("eventId")
            if isinstance(event_id, int):
                numbered.append((notification.method, event_id))
        return numbered

    async def close(self) -> None:
        if self._reader is not None:
            self._reader.cancel()
        await self.client.close()


@asynccontextmanager
async def _connection(process_services: ProcessServices) -> AsyncIterator[_Connection]:
    client_transport, server_transport = memory_transport_pair()
    harness = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=harness.serve)
    connection = _Connection(harness._server, client)
    try:
        await client.initialize(
            ClientInfo(name="announced-ids", version="1"), ClientCapabilities()
        )
        await client.notify("initialized")
        connection.record()
        yield connection
    finally:
        await connection.close()


async def _start(connection: _Connection, cwd: Path) -> tuple[str, int]:
    started = await connection.client.request(
        "session/start",
        {"agentConfig": {"cwd": str(cwd), "autoApprove": True, "headless": True}},
    )
    return started["state"]["session"]["id"], started["state"]["eventId"]


async def _run_turn(connection: _Connection, session_id: str, text: str) -> None:
    done = len(connection.of("turn/completed"))
    await connection.client.request(
        "turn/start",
        {"sessionId": session_id, "message": [{"type": "text", "text": text}]},
    )
    await connection.until("turn/completed", done + 1)


def _assert_one_sequence(numbered: list[tuple[str, int]], watermark: int) -> None:
    ids = [event_id for _method, event_id in numbered]
    assert ids == list(range(watermark + 1, watermark + 1 + len(ids))), repr(numbered)


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config", "model_creates_a_pr")
async def test_a_pr_artifact_takes_the_next_id_of_the_session(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    async with _connection(process_services) as connection:
        session_id, watermark = await _start(connection, tmp_path)

        await _run_turn(connection, session_id, "Open the PR")

        numbered = connection.numbered(session_id)
        assert "artifacts/created" in [method for method, _ in numbered]
        _assert_one_sequence(numbered, watermark)
        read = await connection.client.request(
            "session/read", {"sessionId": session_id}
        )
        assert read["state"]["eventId"] >= numbered[-1][1]


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config", "model_creates_a_pr")
async def test_folder_and_entry_announcements_continue_the_session_sequence(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    async with _connection(process_services) as connection:
        session_id, watermark = await _start(connection, tmp_path)
        await _run_turn(connection, session_id, "Open the PR")
        read = await connection.client.request(
            "session/read", {"sessionId": session_id}
        )
        entry = validate_history_entry(read["state"]["history"][0])
        moved = str(tmp_path / "moved")

        await connection.server.notify(
            "session/updated",
            SessionUpdatedParams(
                event_id=0,
                session_id=session_id,
                patch=[JsonPatchOperation(op="replace", path="/cwd", value=moved)],
                emitted_at=now_ms(),
            ),
        )
        await connection.server.notify(
            "history/entryAdded",
            HistoryEntryAddedParams(
                event_id=0,
                session_id=session_id,
                emitted_at=now_ms(),
                entry=entry.model_copy(update={"id": "announced-entry"}),
            ),
        )
        await connection.client.request(
            "session/rename", {"sessionId": session_id, "title": "Renamed"}
        )
        await connection.until("history/entryAdded", 1)
        async with asyncio.timeout(_WAIT_S):
            while not any(
                patch["path"] == "/title"
                for update in connection.of("session/updated")
                for patch in update["patch"]
            ):
                await asyncio.sleep(0.01)

        numbered = connection.numbered(session_id)
        _assert_one_sequence(numbered, watermark)
        announced = [
            update["eventId"]
            for update in connection.of("session/updated")
            if update["patch"][0]["path"] == "/cwd"
            and update["patch"][0]["value"] == moved
        ]
        added = [
            added["eventId"]
            for added in connection.of("history/entryAdded")
            if added["entry"]["id"] == "announced-entry"
        ]
        assert len(announced) == 1
        assert added == [announced[0] + 1]


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config")
async def test_an_announcement_for_another_session_is_not_numbered_on_this_one(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    async with _connection(process_services) as connection:
        session_id, _watermark = await _start(connection, tmp_path)
        before = connection.numbered(session_id)
        artifact = {
            "id": "018f3a2b-1c2d-7e8f-9a0b-1c2d3e4f5a6b",
            "sessionId": "another-session",
            "provider": "github",
            "externalKey": "github.com/mistralai/vibe/pull/7",
            "externalUrl": "https://github.com/mistralai/vibe/pull/7",
            "discoveredAt": "2026-10-18T10:00:00+00:00",
        }

        await connection.server.notify(
            "artifacts/updated",
            ArtifactUpdatedParams.model_validate({
                "eventId": 0,
                "sessionId": "another-session",
                "emittedAt": now_ms(),
                "artifact": artifact,
            }),
        )
        await connection.until("artifacts/updated")

        # It keeps the server's own sequence of that session, and nothing is
        # numbered on the open session's.
        assert connection.of("artifacts/updated")[0]["eventId"] == 1
        assert connection.numbered(session_id) == before


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config", "model_creates_a_pr")
async def test_an_announcement_outside_a_pr_scan_goes_out_at_once(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    # Only an update's PR scan holds announcements: another update window,
    # such as a subagent's goal progress, does not.
    async with _connection(process_services) as connection:
        session_id, watermark = await _start(connection, tmp_path)
        await _run_turn(connection, session_id, "Open the PR")
        [created] = connection.of("artifacts/created")
        root = connection.server._root
        assert isinstance(root, UnifiedHarnessBackendAdapter)
        root._translating_update = True
        try:
            await connection.server.notify(
                "artifacts/updated",
                ArtifactUpdatedParams.model_validate({
                    "eventId": 0,
                    "sessionId": session_id,
                    "emittedAt": now_ms(),
                    "artifact": created["artifact"],
                }),
            )
            await connection.until("artifacts/updated")
        finally:
            root._translating_update = False

        _assert_one_sequence(connection.numbered(session_id), watermark)


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config", "model_creates_a_pr")
async def test_an_announcement_never_overtakes_one_held_before_it(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    # A scan that ends without its update being translated (it raised) leaves
    # its announcement held: a later one waits behind it.
    async with _connection(process_services) as connection:
        session_id, watermark = await _start(connection, tmp_path)
        await _run_turn(connection, session_id, "Open the PR")
        [created] = connection.of("artifacts/created")
        root = connection.server._root
        assert isinstance(root, UnifiedHarnessBackendAdapter)

        first, second = (
            "018f3a2b-1c2d-7e8f-9a0b-000000000001",
            "018f3a2b-1c2d-7e8f-9a0b-000000000002",
        )

        def artifact_event(artifact_id: str) -> ArtifactUpdatedParams:
            return ArtifactUpdatedParams.model_validate({
                "eventId": 0,
                "sessionId": session_id,
                "emittedAt": now_ms(),
                "artifact": {**created["artifact"], "id": artifact_id},
            })

        root._holding_announcements = 1
        await connection.server.notify("artifacts/updated", artifact_event(first))
        root._holding_announcements = 0
        await connection.server.notify("artifacts/updated", artifact_event(second))
        await _run_turn(connection, session_id, "Again")
        await connection.until("artifacts/updated", 2)

        _assert_one_sequence(connection.numbered(session_id), watermark)
        announced = [
            update["artifact"]["id"]
            for update in connection.of("artifacts/updated")
            if update["artifact"]["id"] in {first, second}
        ]
        assert announced == [first, second]


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config")
async def test_a_dismissed_pr_takes_the_next_id_of_the_session(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    async with _connection(process_services) as connection:
        session_id, watermark = await _start(connection, tmp_path)

        await connection.server.notify(
            "artifacts/dismissed",
            ArtifactDismissedParams.model_validate({
                "eventId": 0,
                "sessionId": session_id,
                "emittedAt": now_ms(),
                "artifact": {
                    "id": "018f3a2b-1c2d-7e8f-9a0b-1c2d3e4f5a6b",
                    "sessionId": session_id,
                    "provider": "github",
                    "externalKey": "github.com/mistralai/vibe/pull/7",
                    "externalUrl": "https://github.com/mistralai/vibe/pull/7",
                    "discoveredAt": "2026-10-18T10:00:00+00:00",
                },
            }),
        )
        await connection.until("artifacts/dismissed")

        numbered = connection.numbered(session_id)
        assert "artifacts/dismissed" in [method for method, _ in numbered]
        _assert_one_sequence(numbered, watermark)


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config")
async def test_an_artifact_off_the_session_stream_goes_out_unnumbered(
    tmp_path: Path, process_services: ProcessServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _connection(process_services) as connection:
        session_id, watermark = await _start(connection, tmp_path)
        root = connection.server._root
        assert isinstance(root, UnifiedHarnessBackendAdapter)
        # As while the session attaches: its stream does not take it.
        monkeypatch.setattr(root, "announce", lambda _method, _params: False)
        artifact = {
            "id": "018f3a2b-1c2d-7e8f-9a0b-1c2d3e4f5a6b",
            "sessionId": session_id,
            "provider": "github",
            "externalKey": "github.com/mistralai/vibe/pull/7",
            "externalUrl": "https://github.com/mistralai/vibe/pull/7",
            "discoveredAt": "2026-10-18T10:00:00+00:00",
        }

        await connection.server.notify(
            "artifacts/updated",
            ArtifactUpdatedParams.model_validate({
                "eventId": 0,
                "sessionId": session_id,
                "emittedAt": now_ms(),
                "artifact": artifact,
            }),
        )
        await connection.until("artifacts/updated")

        # An ID of another sequence would move a client's watermark.
        assert connection.of("artifacts/updated")[0]["eventId"] == 0
        _assert_one_sequence(
            [
                (method, event_id)
                for method, event_id in connection.numbered(session_id)
                if event_id != 0
            ],
            watermark,
        )


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config", "model_creates_a_pr")
async def test_a_restarted_server_numbers_above_the_announced_ids(
    config_dir: Path,
    tmp_path: Path,
    process_services: ProcessServices,
    org_server: FakeOrgConfigServer,
    model_catalog_server: FakeModelCatalogServer,
) -> None:
    _persist_sessions(config_dir, tmp_path)
    async with _connection(process_services) as first:
        session_id, _watermark = await _start(first, tmp_path)
        await _run_turn(first, session_id, "Open the PR")
        [created] = first.of("artifacts/created")
        last_seen = max(event_id for _method, event_id in first.numbered(session_id))
        await first.client.request("session/stop", {"sessionId": session_id})

    # Another process on the same storage.
    restarted = fake_process_services(
        org_server, model_catalog_server=model_catalog_server
    )
    try:
        async with _connection(restarted) as second:
            resumed = await second.client.request(
                "session/resume", {"sessionId": session_id}
            )
            await _run_turn(second, session_id, "Again")
            after_restart = [event_id for _m, event_id in second.numbered(session_id)]
    finally:
        await restarted.close()

    # No ID the first server gave, the artifact's included, is given again.
    assert created["eventId"] <= last_seen <= resumed["state"]["eventId"]
    assert after_restart
    assert min(after_restart) > last_seen


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config", "model_creates_a_pr")
async def test_an_announcement_during_an_update_follows_its_events(
    tmp_path: Path, process_services: ProcessServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A PR refresh that lands after the update's PR scan, while the update is
    # still translated (here during its unseen-state write).
    async with _connection(process_services) as connection:
        session_id, watermark = await _start(connection, tmp_path)
        root = connection.server._root
        assert isinstance(root, UnifiedHarnessBackendAdapter)
        services = root._services
        assert services is not None
        notify = services.notify
        record_unseen = root._record_unseen_transition
        created: list[ArtifactCreatedParams] = []
        fired = False

        # Key on the server's announcement: the client's reader can lag past
        # the turn's last update.
        async def capture(method: str, params: Any) -> None:
            if method == "artifacts/created":
                created.append(params)
            await notify(method, params)

        async def record(previous: Any, current: Any) -> Any:
            nonlocal fired
            if not fired and created:
                fired = True
                await connection.server.notify(
                    "artifacts/updated",
                    ArtifactUpdatedParams(
                        event_id=0,
                        session_id=session_id,
                        emitted_at=now_ms(),
                        artifact=created[0].artifact,
                    ),
                )
            return await record_unseen(previous, current)

        monkeypatch.setattr(services, "notify", capture)
        monkeypatch.setattr(root, "_record_unseen_transition", record)
        await _run_turn(connection, session_id, "Open the PR")
        assert fired
        await connection.until("artifacts/updated")

        _assert_one_sequence(connection.numbered(session_id), watermark)


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config", "model_creates_a_pr")
async def test_an_announcement_while_an_update_s_events_are_queued_follows_them(
    tmp_path: Path, process_services: ProcessServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The Session API stream numbers a batch's events, then awaits before it
    # hands them to the client: an announcement in between, put on the Host's
    # queue, would reach the client first with a later ID.
    async with _connection(process_services) as connection:
        session_id, watermark = await _start(connection, tmp_path)
        root = connection.server._root
        assert isinstance(root, UnifiedHarnessBackendAdapter)
        bump = root._bump_promoted_queued_turn
        fired = False

        async def announce_then_bump(app_event: Any) -> None:
            nonlocal fired
            if not fired:
                fired = True
                assert root.announce(
                    "artifacts/updated",
                    _artifact_event(session_id, {**_ARTIFACT, "sessionId": session_id}),
                )
            await bump(app_event)

        monkeypatch.setattr(root, "_bump_promoted_queued_turn", announce_then_bump)
        await _run_turn(connection, session_id, "Open the PR")
        await connection.until("artifacts/updated")

        assert fired
        _assert_one_sequence(connection.numbered(session_id), watermark)


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config", "model_creates_a_pr")
async def test_an_artifact_announced_once_a_batch_failed_the_stream_goes_out_unnumbered(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    # A failed batch closes every client queue (failing it): numbered into
    # one, the artifact would be dropped and its ID covered by the next read.
    async with _connection(process_services) as connection:
        session_id, _watermark = await _start(connection, tmp_path)
        await _run_turn(connection, session_id, "Open the PR")
        [created] = connection.of("artifacts/created")
        root = connection.server._root
        assert isinstance(root, UnifiedHarnessBackendAdapter)
        path = root._api_path
        if path is None:
            pytest.skip("Only the Session API stream fans out to client queues")

        # Closed rather than failed, so the connection carries on.
        path._end_subscribers()
        assert root.announce(
            "artifacts/updated", _artifact_event(session_id, created["artifact"])
        )
        path._fan_out_held_announcements()
        await connection.until("artifacts/updated")

        assert [update["eventId"] for update in connection.of("artifacts/updated")] == [
            0
        ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config", "model_creates_a_pr")
async def test_an_update_with_no_open_client_queue_leaves_what_is_held(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    # A root update between a failed batch and the stream's end numbers what
    # is held only into an open client queue.
    async with _connection(process_services) as connection:
        session_id, _watermark = await _start(connection, tmp_path)
        await _run_turn(connection, session_id, "Open the PR")
        [created] = connection.of("artifacts/created")
        root = connection.server._root
        assert isinstance(root, UnifiedHarnessBackendAdapter)
        path = root._api_path
        if path is None:
            pytest.skip("Only the Session API stream fans out to client queues")
        state = root._translated_state
        assert state is not None
        held = ("artifacts/updated", _artifact_event(session_id, created["artifact"]))
        root._held_announcements = [held]

        path._end_subscribers()
        numbered, _ = root._translate_snapshot_update(state, state, number_held=True)

        assert numbered == []
        assert root._held_announcements == [held]


def test_a_client_queue_left_at_the_stream_end_gives_its_events() -> None:
    queue: asyncio.Queue[Any] = asyncio.Queue()
    event = SessionBackendEvent(
        event=ArtifactUpdated(PublicSessionArtifact.model_validate(_ARTIFACT)),
        event_id=7,
    )
    queue.put_nowait(event)
    queue.put_nowait(RuntimeError("failed"))
    queue.put_nowait(None)

    assert _events_left(queue) == [event]
    assert queue.empty()


def test_a_client_about_to_subscribe_leaves_only_what_it_lacks() -> None:
    # A reconnect whose snapshot covers the older events' IDs would never get
    # them: they go out off the stream. The newer ones it has queued itself.
    older, newer = (
        SessionBackendEvent(
            event=ArtifactUpdated(PublicSessionArtifact.model_validate(_ARTIFACT)),
            event_id=event_id,
        )
        for event_id in (7, 8)
    )
    ended = _SubscriberQueue()
    assert ended.put(older, 0)
    assert ended.put(newer, 1)
    pending = _SubscriberQueue()
    assert _not_queued_for(pending, ended, [older, newer]) == [older, newer]
    assert pending.put(newer, 1)

    assert _not_queued_for(pending, ended, [older, newer]) == [older]
    # The ended client had already taken the older one.
    assert _not_queued_for(pending, ended, [newer]) == []
    assert _not_queued_for(None, ended, [older, newer]) == [older, newer]


def test_a_client_closed_before_the_reconnect_s_first_event_leaves_all_it_holds() -> (
    None
):
    # Closed, the ending queue takes nothing more: the reconnect's first event
    # is not in it, and every event it still holds came before.
    older = SessionBackendEvent(
        event=ArtifactUpdated(PublicSessionArtifact.model_validate(_ARTIFACT)),
        event_id=7,
    )
    newer = SessionBackendEvent(
        event=ArtifactUpdated(PublicSessionArtifact.model_validate(_ARTIFACT)),
        event_id=8,
    )
    ended = _SubscriberQueue()
    assert ended.put(older, 0)
    ended.close()
    pending = _SubscriberQueue()
    assert not ended.put(newer, 1)
    assert pending.put(newer, 1)

    assert _not_queued_for(pending, ended, [older]) == [older]


_ARTIFACT = {
    "id": "018f3a2b-1c2d-7e8f-9a0b-1c2d3e4f5a6c",
    "sessionId": "018f3a2b-1c2d-7e8f-9a0b-0000000000aa",
    "provider": "github",
    "externalKey": "github.com/mistralai/vibe/pull/8",
    "externalUrl": "https://github.com/mistralai/vibe/pull/8",
    "discoveredAt": "2026-10-18T10:00:00+00:00",
}


def _artifact_event(session_id: str, artifact: dict[str, Any]) -> ArtifactUpdatedParams:
    return ArtifactUpdatedParams.model_validate({
        "eventId": 0,
        "sessionId": session_id,
        "emittedAt": now_ms(),
        "artifact": artifact,
    })


async def _hold_through_a_failed_update(
    connection: _Connection,
    root: UnifiedHarnessBackendAdapter,
    session_id: str,
    artifact: dict[str, Any],
) -> None:
    with pytest.raises(RuntimeError):
        with root._holding_announcements_for_update():
            await connection.server.notify(
                "artifacts/updated", _artifact_event(session_id, artifact)
            )
            raise RuntimeError("the update failed before being translated")


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config", "model_creates_a_pr")
async def test_what_a_failed_update_held_follows_the_next_update(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    async with _connection(process_services) as connection:
        session_id, watermark = await _start(connection, tmp_path)
        await _run_turn(connection, session_id, "Open the PR")
        [created] = connection.of("artifacts/created")
        root = connection.server._root
        assert isinstance(root, UnifiedHarnessBackendAdapter)

        await _hold_through_a_failed_update(
            connection, root, session_id, created["artifact"]
        )
        assert not connection.of("artifacts/updated")
        await _run_turn(connection, session_id, "Again")
        await connection.until("artifacts/updated")

        assert root._held_announcements == []
        _assert_one_sequence(connection.numbered(session_id), watermark)


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config", "model_creates_a_pr")
async def test_what_an_update_numbered_before_failing_still_goes_out(
    tmp_path: Path, process_services: ProcessServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Numbered, then dropped with the failed update, it would be lost: the
    # next read covers its ID and carries no artifacts. The failure ends the
    # client's stream, so it goes out off the stream.
    with pytest.raises((AppServerConnectionClosed, RuntimeError)):
        async with _connection(process_services) as connection:
            session_id, _watermark = await _start(connection, tmp_path)
            await _run_turn(connection, session_id, "Open the PR")
            [created] = connection.of("artifacts/created")
            root = connection.server._root
            assert isinstance(root, UnifiedHarnessBackendAdapter)
            services = root._services
            assert services is not None
            notify = services.notify
            off_the_stream: list[tuple[str, object]] = []

            async def record(method: str, params: Any) -> None:
                off_the_stream.append((method, params))
                await notify(method, params)

            monkeypatch.setattr(services, "notify", record)
            number = root._number_held_announcements

            def number_then_fail(
                state: PublicSessionState,
            ) -> tuple[list[SessionBackendEvent], PublicSessionState]:
                events, state = number(state)
                if events:
                    raise RuntimeError("the update failed after numbering")
                return events, state

            monkeypatch.setattr(root, "_number_held_announcements", number_then_fail)
            held = _artifact_event(session_id, created["artifact"])
            root._held_announcements = [("artifacts/updated", held)]
            with contextlib.suppress(AppServerConnectionClosed):
                await connection.client.request(
                    "turn/start",
                    {
                        "sessionId": session_id,
                        "message": [{"type": "text", "text": "Again"}],
                    },
                )
            async with asyncio.timeout(_WAIT_S):
                while ("artifacts/updated", held) not in off_the_stream:
                    await asyncio.sleep(0.01)


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config", "model_creates_a_pr")
async def test_what_is_held_when_the_stream_ends_goes_out_unnumbered(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    # Numbered on a stream that is over, it would be lost, its ID covered by
    # the next read, which carries no artifacts.
    async with _connection(process_services) as connection:
        session_id, _watermark = await _start(connection, tmp_path)
        await _run_turn(connection, session_id, "Open the PR")
        [created] = connection.of("artifacts/created")
        root = connection.server._root
        assert isinstance(root, UnifiedHarnessBackendAdapter)
        await _hold_through_a_failed_update(
            connection, root, session_id, created["artifact"]
        )

        await root._finish_event_stream()
        await connection.until("artifacts/updated")

        assert connection.of("artifacts/updated")[0]["eventId"] == 0
        assert root._held_announcements == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config", "model_creates_a_pr")
async def test_an_artifact_still_queued_when_the_stream_ends_goes_out_unnumbered(
    tmp_path: Path, process_services: ProcessServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _connection(process_services) as connection:
        session_id, _watermark = await _start(connection, tmp_path)
        await _run_turn(connection, session_id, "Open the PR")
        [created] = connection.of("artifacts/created")
        root = connection.server._root
        assert isinstance(root, UnifiedHarnessBackendAdapter)

        # Numbered onto the stream's queue, which ends before forwarding it:
        # on the Session API path, the queue of its last client.
        left: list[SessionBackendEvent] = []
        if root._api_path is not None:
            monkeypatch.setattr(root._api_path, "_publish_announced", left.append)
        assert root.announce(
            "artifacts/updated", _artifact_event(session_id, created["artifact"])
        )
        await root._finish_event_stream(left)
        await connection.until("artifacts/updated")

        assert [update["eventId"] for update in connection.of("artifacts/updated")] == [
            0
        ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config")
async def test_only_artifacts_held_when_the_stream_ends_go_out(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    # Off the stream, a session/updated would take an ID of another sequence
    # and could move a client's watermark past the session's next event.
    async with _connection(process_services) as connection:
        session_id, _watermark = await _start(connection, tmp_path)
        root = connection.server._root
        assert isinstance(root, UnifiedHarnessBackendAdapter)
        artifact = {
            "id": "018f3a2b-1c2d-7e8f-9a0b-1c2d3e4f5a6b",
            "sessionId": session_id,
            "provider": "github",
            "externalKey": "github.com/mistralai/vibe/pull/7",
            "externalUrl": "https://github.com/mistralai/vibe/pull/7",
            "discoveredAt": "2026-10-18T10:00:00+00:00",
        }
        moved = SessionUpdatedParams(
            event_id=0,
            session_id=session_id,
            patch=[
                JsonPatchOperation(
                    op="replace", path="/cwd", value=str(tmp_path / "moved")
                )
            ],
            emitted_at=now_ms(),
        )
        updates_before = len(connection.of("session/updated"))
        root._held_announcements = [
            ("session/updated", moved),
            ("artifacts/updated", _artifact_event(session_id, artifact)),
        ]

        await root._finish_event_stream()
        await connection.until("artifacts/updated")

        assert connection.of("artifacts/updated")[0]["eventId"] == 0
        assert len(connection.of("session/updated")) == updates_before


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config")
async def test_only_a_root_update_numbers_what_is_held(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    # A compaction's pretranslation would number them ahead of the update
    # still under way.
    async with _connection(process_services) as connection:
        session_id, _watermark = await _start(connection, tmp_path)
        root = connection.server._root
        assert isinstance(root, UnifiedHarnessBackendAdapter)
        state = root._translated_state
        assert state is not None
        artifact = {
            "id": "018f3a2b-1c2d-7e8f-9a0b-1c2d3e4f5a6b",
            "sessionId": session_id,
            "provider": "github",
            "externalKey": "github.com/mistralai/vibe/pull/7",
            "externalUrl": "https://github.com/mistralai/vibe/pull/7",
            "discoveredAt": "2026-10-18T10:00:00+00:00",
        }
        held = ("artifacts/updated", _artifact_event(session_id, artifact))
        root._held_announcements = [held]

        pretranslated, _ = root._translate_snapshot_update(state, state)
        assert pretranslated == []
        assert root._held_announcements == [held]

        numbered, _ = root._translate_snapshot_update(state, state, number_held=True)
        assert len(numbered) == 1
        assert root._held_announcements == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config")
async def test_what_cannot_be_numbered_keeps_the_rest_of_what_is_held(
    tmp_path: Path, process_services: ProcessServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A patch that does not apply, then an artifact of another session: the
    # artifact after them is still numbered, and the foreign one goes out
    # off the stream rather than being lost.
    async with _connection(process_services) as connection:
        session_id, _watermark = await _start(connection, tmp_path)
        root = connection.server._root
        assert isinstance(root, UnifiedHarnessBackendAdapter)
        state = root._translated_state
        assert state is not None

        def artifact(owner: str, number: int) -> dict[str, Any]:
            return {
                "id": f"018f3a2b-1c2d-7e8f-9a0b-1c2d3e4f5a{number:02d}",
                "sessionId": owner,
                "provider": "github",
                "externalKey": f"github.com/mistralai/vibe/pull/{number}",
                "externalUrl": f"https://github.com/mistralai/vibe/pull/{number}",
                "discoveredAt": "2026-10-18T10:00:00+00:00",
            }

        broken = SessionUpdatedParams(
            event_id=0,
            session_id=session_id,
            patch=[JsonPatchOperation(op="remove", path="/id")],
            emitted_at=now_ms(),
        )
        foreign = _artifact_event("another-session", artifact("another-session", 8))
        sent_off_the_stream: list[list[tuple[str, Any]]] = []

        async def send_off_the_stream(held: list[tuple[str, Any]]) -> None:
            sent_off_the_stream.append(held)

        monkeypatch.setattr(root, "_announce_off_the_stream", send_off_the_stream)
        root._held_announcements = [
            ("session/updated", broken),
            ("artifacts/updated", foreign),
            ("artifacts/updated", _artifact_event(session_id, artifact(session_id, 9))),
        ]

        numbered, _ = root._translate_snapshot_update(state, state, number_held=True)
        await asyncio.gather(
            *(
                task
                for task in root._background_announcements
                if task.get_name() == "vibe-unnumbered-announcements"
            )
        )

        assert [event.method for event in numbered] == ["artifacts/updated"]
        assert root._held_announcements == []
        assert sent_off_the_stream == [
            [("session/updated", broken), ("artifacts/updated", foreign)]
        ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config")
async def test_the_next_update_does_not_revert_an_announced_folder_or_worktree(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    # The worktree is announced before the move adopts it and before a turn
    # records it: the next update, rebuilt from what the Host records, must
    # not take back what the client just applied.
    async with _connection(process_services) as connection:
        session_id, _watermark = await _start(connection, tmp_path)
        worktree = tmp_path / "worktree"
        await connection.server.notify(
            "session/updated",
            SessionUpdatedParams(
                event_id=0,
                session_id=session_id,
                patch=[
                    JsonPatchOperation(op="replace", path="/cwd", value=str(worktree)),
                    JsonPatchOperation(
                        op="replace",
                        path="/worktree",
                        value={
                            "name": "qa",
                            "branch": "vibe/qa",
                            "path": str(worktree),
                            "created": True,
                        },
                    ),
                ],
                emitted_at=now_ms(),
            ),
        )
        await connection.client.request(
            "session/rename", {"sessionId": session_id, "title": "Renamed"}
        )
        async with asyncio.timeout(_WAIT_S):
            while not any(
                patch["path"] == "/title"
                for update in connection.of("session/updated")
                for patch in update["patch"]
            ):
                await asyncio.sleep(0.01)

        later = [
            patch["path"]
            for update in connection.of("session/updated")
            if update["patch"][0]
            != {"op": "replace", "path": "/cwd", "value": str(worktree)}
            for patch in update["patch"]
        ]
        assert "/title" in later
        assert "/cwd" not in later
        assert not any(path.startswith("/worktree") for path in later)
