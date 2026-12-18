"""Tests for initialize protocolVersion and bounded events/read replay."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import gc
import json
from pathlib import Path
import tracemalloc
from typing import Any

from pydantic import ValidationError
import pytest

from mistralai_vibe_local_harness.protocol import (
    RustCompletionResult,
    RustCompletionSucceededEvent,
    RustTextContentBlock,
    RustTokenUsage,
)
from mistralai_vibe_local_harness.vibe import _local_actions
from vibe.app_server._connection_protocol import (
    APP_SERVER_PROTOCOL_VERSION,
    ClientCapabilities,
    ClientInfo,
    InitializeParams,
    InitializeResponse,
    ServerInfo,
)
from vibe.app_server._dispatch import RequestFailure
from vibe.app_server._event_replay_buffer import EVENT_GAP_REASON, EventReplayBuffer
from vibe.app_server._model import validate_wire
from vibe.app_server._open_sessions import OpenSessions
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess, create_harness_server
from vibe.app_server._time import now_ms
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import JsonPatchOperation
from vibe.app_server.protocol import (
    MAX_EVENTS_READ_BATCH_SIZE,
    AppServerResponseError,
    ArtifactCreatedParams,
    EventBatch,
    EventsFilter,
    EventsReadParams,
    Notification,
    ProtocolErrorCode,
    PublicSessionArtifact,
    ReplayEvent,
    SessionUpdatedParams,
    SubscriptionsUpdatedParams,
)
from vibe.app_server.server import AppServer
from vibe.app_server.transport import memory_transport_pair

_WAIT_S = 10


def _update_event(
    session_id: str, event_id: int, path: str = "/title"
) -> SessionUpdatedParams:
    return SessionUpdatedParams(
        event_id=event_id,
        session_id=session_id,
        emitted_at=1_000 + event_id,
        patch=[JsonPatchOperation(op="replace", path=path, value=f"v{event_id}")],
    )


def _artifact_event(session_id: str, event_id: int) -> ArtifactCreatedParams:
    return ArtifactCreatedParams(
        event_id=event_id,
        session_id=session_id,
        emitted_at=2_000 + event_id,
        artifact=PublicSessionArtifact(
            id=f"art-{event_id}",
            session_id=session_id,
            provider="github",
            external_key=f"github.com/mistralai/vibe/pull/{event_id}",
            external_url=f"https://github.com/mistralai/vibe/pull/{event_id}",
            display_title=f"PR {event_id}",
            discovered_at="2026-01-01T00:00:00Z",
        ),
    )


def test_initialize_protocol_version_wire_contract_and_backwards_compat() -> None:
    response = InitializeResponse(
        server_info=ServerInfo(name="vibe-app-server", version="1.2.3"),
        protocol_version=APP_SERVER_PROTOCOL_VERSION,
    )
    dumped = response.model_dump(mode="json", by_alias=True)
    assert dumped["protocolVersion"] == APP_SERVER_PROTOCOL_VERSION == 1

    # Older pre-versioned servers omit protocolVersion (and their events/read
    # is an empty stub that never returns stale_cursor); keep absence as None
    # so clients distinguish legacy servers and fall back to session/read.
    legacy = validate_wire(
        InitializeResponse,
        {
            "serverInfo": {"name": "vibe-app-server", "version": "0.9.0"},
            "processId": 42,
            "platformCredentials": False,
        },
    )
    assert legacy.protocol_version is None
    assert "protocolVersion" not in legacy.model_dump(mode="json", by_alias=True)

    # protocolVersion stays response-only so older servers (extra="forbid") never
    # reject newer clients.
    with pytest.raises(ValidationError):
        validate_wire(
            InitializeParams,
            {"clientInfo": {"name": "test", "version": "1.0.0"}, "protocolVersion": 1},
        )

    # EventsReadParams enforces strict batchSize bounds (1..MAX_EVENTS_READ_BATCH_SIZE).
    with pytest.raises(ValidationError):
        validate_wire(EventsReadParams, {"batchSize": 0})
    with pytest.raises(ValidationError):
        validate_wire(EventsReadParams, {"batchSize": MAX_EVENTS_READ_BATCH_SIZE + 1})
    with pytest.raises(ValidationError):
        validate_wire(EventsReadParams, {"afterEventId": -1})


def test_replay_buffer_filtering_ordering_and_pagination() -> None:
    buf = EventReplayBuffer(max_events_per_session=16, max_sessions=8)
    buf.register_session("root-1", baseline_event_id=0)
    buf.record("session/updated", _update_event("root-1", 1))
    buf.record("session/updated", _update_event("child-1", 1), root_session_id="root-1")
    buf.record("artifacts/created", _artifact_event("root-1", 2))
    buf.record("session/updated", _update_event("root-1", 3))
    # Unnumbered (event_id == 0) and duplicate/non-monotonic IDs are ignored.
    buf.record("artifacts/created", _artifact_event("root-1", 0))
    buf.record("session/updated", _update_event("root-1", 3))
    buf.record("session/updated", _update_event("root-1", 2))

    # Default (empty filters) scopes strictly to attached_root_id, never child.
    page1 = buf.read(
        EventsReadParams(after_event_id=0, batch_size=2), attached_root_id="root-1"
    )
    assert [e.event_id for e in page1.events] == [1, 2]
    assert all(e.session_id == "root-1" for e in page1.events)
    assert page1.oldest_event_id == 1
    assert page1.has_more is True

    page2 = buf.read(
        EventsReadParams(after_event_id=2, batch_size=2), attached_root_id="root-1"
    )
    assert [e.event_id for e in page2.events] == [3]
    assert page2.oldest_event_id == 1
    assert page2.has_more is False

    # eventTypes filter preserves true retention floor (oldest_event_id).
    artifacts = buf.read(
        EventsReadParams(
            after_event_id=0,
            filters=EventsFilter(
                session_ids=["root-1"], event_types=["artifacts/created"]
            ),
        ),
        attached_root_id="root-1",
    )
    assert [(e.method, e.event_id) for e in artifacts.events] == [
        ("artifacts/created", 2)
    ]
    assert artifacts.oldest_event_id == 1
    assert artifacts.events[0].params["artifact"]["id"] == "art-2"  # type: ignore[index]

    # Single-session child replay works via filters.sessionIds: [child_id].
    child_batch = buf.read(
        EventsReadParams(
            after_event_id=0, filters=EventsFilter(session_ids=["child-1"])
        ),
        attached_root_id="root-1",
    )
    assert [(e.session_id, e.event_id) for e in child_batch.events] == [("child-1", 1)]
    assert child_batch.oldest_event_id == 1

    # Multi-session filter forms are rejected with invalid_params (with or without afterEventId).
    for invalid_params in (
        EventsReadParams(filters=EventsFilter(root_session_ids=["root-1"])),
        EventsReadParams(filters=EventsFilter(parent_session_ids=["root-1"])),
        EventsReadParams(filters=EventsFilter(session_ids=["root-1", "child-1"])),
        EventsReadParams(filters=EventsFilter(session_ids=["root-1", "root-1"])),
        EventsReadParams(
            after_event_id=0, filters=EventsFilter(session_ids=["root-1", "child-1"])
        ),
    ):
        with pytest.raises(RequestFailure) as multi_err:
            buf.read(invalid_params, attached_root_id="root-1")
        assert multi_err.value.code is ProtocolErrorCode.INVALID_PARAMS

    # Empty filters with no attached root returns empty batch (no leaks).
    assert buf.read(EventsReadParams(), attached_root_id=None) == EventBatch()
    with pytest.raises(RequestFailure) as unattached_err:
        buf.read(EventsReadParams(after_event_id=0), attached_root_id=None)
    assert unattached_err.value.code is ProtocolErrorCode.INVALID_PARAMS


# Deep enough to reach this test's frame from any allocation under ``record``.
_TRACED_FRAMES = 32


def test_retained_events_stay_close_to_their_wire_size_in_memory() -> None:
    buf = EventReplayBuffer(max_events_per_session=512)
    buf.register_session("root-1", baseline_event_id=0)
    gc.collect()
    # Count only allocations made from this test, in it or in the buffer it calls:
    # threads left by other tests on the worker allocate too.
    tracemalloc.start(_TRACED_FRAMES)
    try:
        for event_id in range(1, 301):
            buf.record(
                "session/updated",
                _update_event("root-1", event_id, path="/title/" + "é" * 40),
            )
        gc.collect()
        snapshot = tracemalloc.take_snapshot()
    finally:
        tracemalloc.stop()
    from_this_test = snapshot.filter_traces([
        tracemalloc.Filter(True, __file__, all_frames=True)
    ])
    retained = sum(stat.size for stat in from_this_test.statistics("filename"))

    assert buf.total_bytes > 0
    # The buffer holds the encoded bytes, so less means stacks were cut off.
    assert buf.total_bytes <= retained <= 2 * buf.total_bytes


def test_replayed_events_equal_the_notifications_that_were_recorded() -> None:
    buf = EventReplayBuffer()
    buf.register_session("root-1", baseline_event_id=0)
    recorded = [
        _update_event("root-1", 1, path="/title/é\u2028😀"),
        _artifact_event("root-1", 2),
    ]
    buf.record("session/updated", recorded[0])
    buf.record("artifacts/created", recorded[1])

    batch = buf.read(EventsReadParams(after_event_id=0), attached_root_id="root-1")

    assert [(e.event_id, e.session_id, e.method) for e in batch.events] == [
        (1, "root-1", "session/updated"),
        (2, "root-1", "artifacts/created"),
    ]
    assert [e.params for e in batch.events] == [
        event.model_dump(mode="json", by_alias=True) for event in recorded
    ]


def test_the_retained_size_of_an_event_is_its_wire_size() -> None:
    buf = EventReplayBuffer()
    notification = _update_event("root-1", 1, path="/title/é")

    buf.record("session/updated", notification)

    wire = ReplayEvent(
        event_id=1,
        session_id="root-1",
        method="session/updated",
        params=notification.model_dump(mode="json", by_alias=True),
    ).model_dump(mode="json", by_alias=True)
    assert buf.total_bytes == len(json.dumps(wire, separators=(",", ":")).encode())


def test_an_event_nested_as_deep_as_it_was_recorded_is_still_replayed() -> None:
    buf = EventReplayBuffer()
    buf.register_session("root-1", baseline_event_id=0)
    nested: Any = "leaf"
    for _ in range(200):
        nested = [nested]
    deep = SessionUpdatedParams(
        event_id=2,
        session_id="root-1",
        emitted_at=1,
        patch=[JsonPatchOperation(op="replace", path="/title", value=nested)],
    )
    buf.record("session/updated", _update_event("root-1", 1))
    buf.record("session/updated", deep)
    buf.record("session/updated", _update_event("root-1", 3))

    batch = buf.read(EventsReadParams(after_event_id=0), attached_root_id="root-1")

    assert [e.event_id for e in batch.events] == [1, 2, 3]


def test_replay_buffer_bounded_eviction_and_gap_signaling() -> None:
    buf = EventReplayBuffer(max_events_per_session=3, max_sessions=4)
    buf.register_session("s1", baseline_event_id=10)

    # Empty buffer still detects a gap before the attach baseline watermark.
    with pytest.raises(RequestFailure) as baseline_gap:
        buf.read(EventsReadParams(after_event_id=9), attached_root_id="s1")
    assert baseline_gap.value.code is ProtocolErrorCode.STALE_CURSOR
    assert baseline_gap.value.data == {
        "reason": EVENT_GAP_REASON,
        "sessionId": "s1",
        "afterEventId": 9,
        "oldestEventId": None,
    }

    # Exact baseline watermark is caught up.
    caught_up = buf.read(EventsReadParams(after_event_id=10), attached_root_id="s1")
    assert caught_up == EventBatch(events=[], oldest_event_id=None, has_more=False)

    # Emit 5 events (11..15); maxlen=3 evicts 11, 12 leaving [13, 14, 15].
    for eid in range(11, 16):
        buf.record("session/updated", _update_event("s1", eid))

    # Boundary: after_event_id == oldest - 1 (12) has no gap; event 13 is next.
    exact = buf.read(EventsReadParams(after_event_id=12), attached_root_id="s1")
    assert [e.event_id for e in exact.events] == [13, 14, 15]
    assert exact.oldest_event_id == 13

    # Boundary: after_event_id == oldest - 2 (11) triggers event_gap even when
    # eventTypes would have matched nothing in the remaining window.
    with pytest.raises(RequestFailure) as evicted_gap:
        buf.read(
            EventsReadParams(
                after_event_id=11,
                filters=EventsFilter(event_types=["artifacts/created"]),
            ),
            attached_root_id="s1",
        )
    assert evicted_gap.value.code is ProtocolErrorCode.STALE_CURSOR
    assert evicted_gap.value.data == {
        "reason": EVENT_GAP_REASON,
        "sessionId": "s1",
        "afterEventId": 11,
        "oldestEventId": 13,
    }


def test_replay_buffer_bounds_total_sessions_and_protects_active_root() -> None:
    buf = EventReplayBuffer(max_events_per_session=4, max_sessions=2)
    buf.register_session("root-1", baseline_event_id=0)
    buf.record("session/updated", _update_event("root-1", 1))
    # Churn children rooted at root-1 past max_sessions=2.
    buf.record("session/updated", _update_event("child-1", 1), root_session_id="root-1")
    buf.record("session/updated", _update_event("child-2", 1), root_session_id="root-1")

    # Active root stays retained; oldest child was LRU-evicted.
    root_batch = buf.read(EventsReadParams(after_event_id=0), attached_root_id="root-1")
    assert [e.event_id for e in root_batch.events] == [1]

    with pytest.raises(RequestFailure) as evicted:
        buf.read(
            EventsReadParams(
                after_event_id=0, filters=EventsFilter(session_ids=["child-1"])
            ),
            attached_root_id="root-1",
        )
    assert evicted.value.code is ProtocolErrorCode.STALE_CURSOR
    assert evicted.value.data == {
        "reason": EVENT_GAP_REASON,
        "sessionId": "child-1",
        "afterEventId": 0,
        "oldestEventId": None,
    }


@pytest.fixture
def fake_simple_model(monkeypatch: pytest.MonkeyPatch) -> None:
    async def execute_completion(action: Any, *_args: Any, **_kwargs: Any) -> Any:
        return RustCompletionSucceededEvent(
            action_id=action.action_id,
            result=RustCompletionResult(
                parts=[RustTextContentBlock(text="hello")],
                finish_reason="stop",
                usage=RustTokenUsage(input_tokens=1, output_tokens=1, total_tokens=2),
            ),
        )

    monkeypatch.setattr(_local_actions, "execute_completion", execute_completion)


class _Conn:
    def __init__(self, server: AppServer, client: AppServerClient) -> None:
        self.server = server
        self.client = client
        self.notifications: list[Notification] = []
        self._reader: asyncio.Task[None] | None = None
        self._notify_event = asyncio.Event()

    def start_reading(self) -> None:
        async def read() -> None:
            async for message in self.client.incoming():
                if isinstance(message, Notification):
                    self.notifications.append(message)
                    self._notify_event.set()

        self._reader = asyncio.create_task(read())

    async def wait_for(self, method: str, count: int = 1) -> None:
        async with asyncio.timeout(_WAIT_S):
            while sum(1 for n in self.notifications if n.method == method) < count:
                self._notify_event.clear()
                if sum(1 for n in self.notifications if n.method == method) >= count:
                    return
                await self._notify_event.wait()

    async def close(self) -> None:
        if self._reader is not None:
            self._reader.cancel()
        await self.client.close()


@asynccontextmanager
async def _open_conn(
    proc_services: ProcessServices, *, open_sessions: OpenSessions | None = None
) -> AsyncIterator[tuple[_Conn, InitializeResponse]]:
    client_transport, server_transport = memory_transport_pair()
    harness = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=proc_services),
        open_sessions=open_sessions,
    )
    client = AppServerClient(client_transport, run_peer=harness.serve)
    conn = _Conn(harness._server, client)
    try:
        init = await client.initialize(
            ClientInfo(name="replay-test", version="1.0"), ClientCapabilities()
        )
        await client.notify("initialized")
        conn.start_reading()
        yield conn, init
    finally:
        await conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "session_api", ["true", "false"], ids=["session_api", "direct"]
)
@pytest.mark.usefixtures("fake_model_config", "fake_simple_model")
async def test_app_server_initialize_and_events_read_capture_stream_and_announced_events(
    tmp_path: Path,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
    session_api: str,
) -> None:
    monkeypatch.setenv("VIBE_EXPERIMENTAL_LOCAL_RUNTIME_SESSION_API", session_api)
    async with _open_conn(process_services) as (conn, init):
        assert init.protocol_version == APP_SERVER_PROTOCOL_VERSION

        started = await conn.client.request(
            "session/start",
            {
                "agentConfig": {
                    "cwd": str(tmp_path),
                    "autoApprove": True,
                    "headless": True,
                }
            },
        )
        session_id = started["state"]["session"]["id"]
        watermark = started["state"]["eventId"]

        # Before any events, reading from attach watermark succeeds with empty batch.
        initial = validate_wire(
            EventBatch,
            await conn.client.request("events/read", {"afterEventId": watermark}),
        )
        assert initial == EventBatch(events=[], oldest_event_id=None, has_more=False)

        await conn.client.request(
            "turn/start",
            {"sessionId": session_id, "message": [{"type": "text", "text": "Hi"}]},
        )
        await conn.wait_for("turn/completed", 1)

        # Host-announced session event takes the next ID of the session's sequence
        # and is captured uniformly in events/read.
        await conn.server.notify(
            "session/updated",
            SessionUpdatedParams(
                event_id=0,
                session_id=session_id,
                emitted_at=now_ms(),
                patch=[
                    JsonPatchOperation(
                        op="replace", path="/cwd", value=str(tmp_path / "moved")
                    )
                ],
            ),
        )
        await conn.wait_for("session/updated", 1)

        # Replay all events from watermark (with pagination).
        replayed: list[tuple[str, int]] = []
        cursor = watermark
        while True:
            batch = validate_wire(
                EventBatch,
                await conn.client.request(
                    "events/read", {"afterEventId": cursor, "batchSize": 2}
                ),
            )
            assert batch.oldest_event_id == watermark + 1
            for event in batch.events:
                assert event.session_id == session_id
                replayed.append((event.method, event.event_id))
                cursor = event.event_id
            if not batch.has_more:
                break

        live = [
            (n.method, n.params["eventId"])
            for n in conn.notifications
            if isinstance(n.params, dict)
            and n.params.get("sessionId") == session_id
            and isinstance(n.params.get("eventId"), int)
            and n.params["eventId"] > watermark
        ]
        assert replayed == live
        assert any(method == "turn/completed" for method, _ in replayed)
        assert any(method == "session/updated" for method, _ in replayed)

        # Cleanup: starting a new session discards the previous session's buffer.
        started2 = await conn.client.request(
            "session/start",
            {
                "agentConfig": {
                    "cwd": str(tmp_path),
                    "autoApprove": True,
                    "headless": True,
                }
            },
        )
        session_id_2 = started2["state"]["session"]["id"]
        assert session_id_2 != session_id

        with pytest.raises(AppServerResponseError) as old_gap:
            await conn.client.request(
                "events/read",
                {"afterEventId": watermark, "filters": {"sessionIds": [session_id]}},
            )
        assert old_gap.value.error.code is ProtocolErrorCode.STALE_CURSOR
        assert isinstance(old_gap.value.error.data, dict)
        assert old_gap.value.error.data["reason"] == EVENT_GAP_REASON

        # Deleting the second session also purges its retained replay buffer.
        await conn.client.request(
            "turn/start",
            {"sessionId": session_id_2, "message": [{"type": "text", "text": "Bye"}]},
        )
        await conn.wait_for("turn/completed", 2)
        await conn.client.request("session/delete", {"sessionId": session_id_2})

        after_delete = validate_wire(
            EventBatch,
            await conn.client.request(
                "events/read", {"filters": {"sessionIds": [session_id_2]}}
            ),
        )
        assert after_delete.events == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config", "fake_simple_model")
async def test_shared_server_events_read_isolates_connections(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    shared_sessions = OpenSessions()
    shared_sessions.enforce_ownership()

    async with (
        _open_conn(process_services, open_sessions=shared_sessions) as (holder, _),
        _open_conn(process_services, open_sessions=shared_sessions) as (other, _),
    ):
        started = await holder.client.request(
            "session/start",
            {
                "agentConfig": {
                    "cwd": str(tmp_path),
                    "autoApprove": True,
                    "headless": True,
                }
            },
        )
        held_id = started["state"]["session"]["id"]
        watermark = started["state"]["eventId"]

        await holder.client.request(
            "turn/start",
            {"sessionId": held_id, "message": [{"type": "text", "text": "Secret"}]},
        )
        await holder.wait_for("turn/completed", 1)

        # Holder replays its own session's events.
        holder_batch = validate_wire(
            EventBatch,
            await holder.client.request("events/read", {"afterEventId": watermark}),
        )
        assert len(holder_batch.events) > 0
        assert all(e.session_id == held_id for e in holder_batch.events)

        # Another connection on the shared server never leaks holder's events:
        # without a cursor it gets an empty batch (not a write conflict).
        other_empty = validate_wire(
            EventBatch,
            await other.client.request(
                "events/read", {"filters": {"sessionIds": [held_id]}}
            ),
        )
        assert other_empty == EventBatch(
            events=[], oldest_event_id=None, has_more=False
        )

        # With a cursor, the other connection fails closed with event_gap so it
        # falls back to session/read instead of assuming it is caught up.
        with pytest.raises(AppServerResponseError) as other_gap:
            await other.client.request(
                "events/read",
                {"afterEventId": watermark, "filters": {"sessionIds": [held_id]}},
            )
        assert other_gap.value.error.code is ProtocolErrorCode.STALE_CURSOR
        assert isinstance(other_gap.value.error.data, dict)
        assert other_gap.value.error.data["reason"] == EVENT_GAP_REASON
        assert other_gap.value.error.data["oldestEventId"] is None


@pytest.mark.asyncio
async def test_same_session_resume_preserves_replay_baseline_and_child_session_replay(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    async with _open_conn(process_services) as (conn, _):
        started = await conn.client.request(
            "session/start",
            {
                "agentConfig": {
                    "cwd": str(tmp_path),
                    "autoApprove": True,
                    "headless": True,
                }
            },
        )
        sid = started["state"]["session"]["id"]

        await conn.client.request(
            "session/rename", {"sessionId": sid, "title": "First Title"}
        )
        await conn.wait_for("session/updated", 1)

        # Resuming the same session constructs a fresh backend with the same ID;
        # shutdown of the previous backend must not wipe the new baseline.
        resumed = await conn.client.request("session/resume", {"sessionId": sid})
        resumed_watermark = resumed["state"]["eventId"]

        empty_after_resume = validate_wire(
            EventBatch,
            await conn.client.request(
                "events/read", {"afterEventId": resumed_watermark}
            ),
        )
        assert empty_after_resume.events == []

        await conn.client.request(
            "session/rename", {"sessionId": sid, "title": "Second Title"}
        )
        await conn.wait_for("session/updated", 2)

        replayed = validate_wire(
            EventBatch,
            await conn.client.request(
                "events/read", {"afterEventId": resumed_watermark}
            ),
        )
        assert len(replayed.events) >= 1
        assert all(e.event_id > resumed_watermark for e in replayed.events)

        # Child session notifications replay via single-session filters.sessionIds;
        # multi-session filters are rejected over JSON-RPC with invalid_params.
        assert conn.server._root is not None
        await conn.server._route_notification(
            "session/updated",
            _update_event("child-1", 1),
            child_session=True,
            source_root=conn.server._root,
            source_root_id=sid,
        )
        child_batch = validate_wire(
            EventBatch,
            await conn.client.request(
                "events/read", {"filters": {"sessionIds": ["child-1"]}}
            ),
        )
        assert [(e.session_id, e.event_id) for e in child_batch.events] == [
            ("child-1", 1)
        ]

        for rejected_filters in (
            {"rootSessionIds": [sid]},
            {"parentSessionIds": [sid]},
            {"sessionIds": [sid, "child-1"]},
        ):
            with pytest.raises(AppServerResponseError) as err:
                await conn.client.request("events/read", {"filters": rejected_filters})
            assert err.value.error.code == ProtocolErrorCode.INVALID_PARAMS


@pytest.mark.asyncio
async def test_reconnectable_server_clears_replay_on_disconnect_and_reattaches_cleanly(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    client1_t, server1_t = memory_transport_pair()
    harness = await create_harness_server(
        server1_t,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    server = harness._server
    client1 = AppServerClient(
        client1_t,
        run_peer=lambda: server.serve_connection(server1_t, close_on_disconnect=False),
    )
    conn1 = _Conn(server, client1)
    try:
        await client1.initialize(
            ClientInfo(name="reconnect-1", version="1.0"), ClientCapabilities()
        )
        await client1.notify("initialized")
        conn1.start_reading()

        started = await client1.request(
            "session/start",
            {
                "agentConfig": {
                    "cwd": str(tmp_path),
                    "autoApprove": True,
                    "headless": True,
                }
            },
        )
        sid = started["state"]["session"]["id"]
        watermark1 = started["state"]["eventId"]
        await client1.request("session/rename", {"sessionId": sid, "title": "C1"})
        await conn1.wait_for("session/updated", 1)
    finally:
        await conn1.close()

    # Notifications while disconnected must not be buffered.
    assert server._root is not None
    await server._route_notification(
        "session/updated",
        _update_event(sid, 999),
        source_root=server._root,
        source_root_id=sid,
    )

    client2_t, server2_t = memory_transport_pair()
    client2 = AppServerClient(
        client2_t,
        run_peer=lambda: server.serve_connection(server2_t, close_on_disconnect=False),
    )
    conn2 = _Conn(server, client2)
    try:
        await client2.initialize(
            ClientInfo(name="reconnect-2", version="1.0"), ClientCapabilities()
        )
        await client2.notify("initialized")
        conn2.start_reading()

        # Unattached new connection must not see client 1's events or events
        # emitted while disconnected.
        unattached = validate_wire(EventBatch, await client2.request("events/read", {}))
        assert unattached == EventBatch(events=[], oldest_event_id=None, has_more=False)

        with pytest.raises(AppServerResponseError) as gap:
            await client2.request(
                "events/read",
                {"afterEventId": watermark1, "filters": {"sessionIds": [sid]}},
            )
        assert gap.value.error.code is ProtocolErrorCode.STALE_CURSOR
        assert isinstance(gap.value.error.data, dict)
        assert gap.value.error.data["reason"] == EVENT_GAP_REASON

        # Re-attaching via session/resume re-registers the baseline watermark on
        # the already-running backend.
        resumed = await client2.request("session/resume", {"sessionId": sid})
        watermark2 = resumed["state"]["eventId"]

        caught_up = validate_wire(
            EventBatch,
            await client2.request("events/read", {"afterEventId": watermark2}),
        )
        assert caught_up.events == []

        await client2.request("session/rename", {"sessionId": sid, "title": "C2"})
        await conn2.wait_for("session/updated", 1)

        after_rename = validate_wire(
            EventBatch,
            await client2.request("events/read", {"afterEventId": watermark2}),
        )
        assert len(after_rename.events) >= 1
        assert all(e.event_id > watermark2 for e in after_rename.events)
    finally:
        await conn2.close()
        await server.close()


def test_replay_buffer_rejects_ahead_cursor_and_discontinuity() -> None:
    buf = EventReplayBuffer(max_events_per_session=8, max_sessions=4)
    buf.register_session("s1", baseline_event_id=5)

    # Exact attach baseline succeeds on empty buffer; below or ahead fails closed.
    assert (
        buf.read(EventsReadParams(after_event_id=5), attached_root_id="s1").events == []
    )
    for invalid_cursor in (4, 6):
        with pytest.raises(RequestFailure) as err:
            buf.read(
                EventsReadParams(after_event_id=invalid_cursor), attached_root_id="s1"
            )
        assert err.value.code is ProtocolErrorCode.STALE_CURSOR
        assert isinstance(err.value.data, dict)
        assert err.value.data["reason"] == EVENT_GAP_REASON

    # Non-empty buffer rejects cursors past the latest retained ID.
    buf.record("session/updated", _update_event("s1", 6))
    buf.record("session/updated", _update_event("s1", 7))
    with pytest.raises(RequestFailure) as ahead:
        buf.read(EventsReadParams(after_event_id=8), attached_root_id="s1")
    assert ahead.value.code is ProtocolErrorCode.STALE_CURSOR
    assert isinstance(ahead.value.data, dict)
    assert ahead.value.data["oldestEventId"] == 6

    # Incoming discontinuity (event 9 skipping 8) drops pre-gap events so replay
    # never silently skips 8.
    buf.record("session/updated", _update_event("s1", 9))
    with pytest.raises(RequestFailure) as gap:
        buf.read(EventsReadParams(after_event_id=7), attached_root_id="s1")
    assert gap.value.code is ProtocolErrorCode.STALE_CURSOR
    assert isinstance(gap.value.data, dict)
    assert gap.value.data["oldestEventId"] == 9
    after_gap = buf.read(EventsReadParams(after_event_id=8), attached_root_id="s1")
    assert [e.event_id for e in after_gap.events] == [9]

    # Re-registering an authoritative snapshot ahead of the retained tip drops
    # the uncovered window and adopts the newer baseline watermark.
    buf.register_session("s1", baseline_event_id=12)
    with pytest.raises(RequestFailure) as stale_tip:
        buf.read(EventsReadParams(after_event_id=9), attached_root_id="s1")
    assert stale_tip.value.code is ProtocolErrorCode.STALE_CURSOR
    assert (
        buf.read(EventsReadParams(after_event_id=12), attached_root_id="s1").events
        == []
    )


def test_replay_buffer_byte_budgets_evict_oversized_and_paginate_replies() -> None:
    def _sized_event(
        session_id: str, event_id: int, size: int, char: str = "x"
    ) -> SessionUpdatedParams:
        return SessionUpdatedParams(
            event_id=event_id,
            session_id=session_id,
            emitted_at=1_700_000_000_000 + event_id,
            patch=[JsonPatchOperation(op="replace", path="/title", value=char * size)],
        )

    # Oversized single event is omitted and advances the watermark to force event_gap.
    buf = EventReplayBuffer(
        max_events_per_session=16,
        max_sessions=4,
        max_total_bytes=4096,
        max_event_bytes=512,
        max_reply_bytes=800,
    )
    buf.register_session("s1", baseline_event_id=0)
    buf.record("session/updated", _sized_event("s1", 1, 100))
    buf.record("session/updated", _sized_event("s1", 2, 100))
    assert buf.total_bytes > 0

    buf.record("session/updated", _sized_event("s1", 3, 2000))
    assert buf.total_bytes == 0
    with pytest.raises(RequestFailure) as omitted_gap:
        buf.read(EventsReadParams(after_event_id=2), attached_root_id="s1")
    assert omitted_gap.value.code is ProtocolErrorCode.STALE_CURSOR
    assert isinstance(omitted_gap.value.data, dict)
    assert omitted_gap.value.data["reason"] == EVENT_GAP_REASON
    # Exact watermark at the omitted event succeeds, and subsequent events replay.
    assert (
        buf.read(EventsReadParams(after_event_id=3), attached_root_id="s1").events == []
    )
    buf.record("session/updated", _sized_event("s1", 4, 100))
    buf.record("session/updated", _sized_event("s1", 5, 100))
    buf.record("session/updated", _sized_event("s1", 6, 100))

    # Reply byte cap splits batch even when batchSize allows more events, and
    # the serialized JSON-RPC line stays within max_reply_bytes (including CJK
    # payloads that expand under the transport's ASCII JSON escaping).
    cjk_budget = 1400
    cjk_buf = EventReplayBuffer(
        max_events_per_session=16,
        max_sessions=4,
        max_total_bytes=10_000,
        max_event_bytes=1200,
        max_reply_bytes=cjk_budget,
    )
    cjk_buf.register_session("s1", baseline_event_id=0)
    cjk_buf.record("session/updated", _sized_event("s1", 1, 100, char="中"))
    cjk_buf.record("session/updated", _sized_event("s1", 2, 100, char="中"))
    page1 = cjk_buf.read(
        EventsReadParams(after_event_id=0, batch_size=100), attached_root_id="s1"
    )
    assert len(page1.events) == 1
    assert page1.has_more is True
    encoded_line = (
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "result": page1.model_dump(mode="json", by_alias=True),
            },
            separators=(",", ":"),
        ).encode()
        + b"\n"
    )
    assert len(encoded_line) <= cjk_budget

    # Total byte budget evicts non-protected sessions first and stays <= budget.
    tight = EventReplayBuffer(
        max_events_per_session=16,
        max_sessions=8,
        max_total_bytes=700,
        max_event_bytes=400,
        max_reply_bytes=700,
    )
    tight.record("session/updated", _sized_event("other", 1, 150))
    tight.record("session/updated", _sized_event("other", 2, 150))
    tight.record("session/updated", _sized_event("active", 1, 150))
    tight.record("session/updated", _sized_event("active", 2, 150))
    assert tight.total_bytes <= 700
    assert (
        tight.read(
            EventsReadParams(filters=EventsFilter(session_ids=["other"])),
            attached_root_id="active",
        ).events
        == []
    )
    assert (
        len(
            tight.read(
                EventsReadParams(filters=EventsFilter(session_ids=["active"])),
                attached_root_id="active",
            ).events
        )
        >= 1
    )

    # With max_sessions=1, a child bucket rejected to protect the root does not
    # leak orphaned bytes into total_bytes.
    single = EventReplayBuffer(
        max_events_per_session=8,
        max_sessions=1,
        max_total_bytes=2048,
        max_event_bytes=1024,
        max_reply_bytes=2048,
    )
    single.register_session("root", baseline_event_id=0)
    single.record("session/updated", _sized_event("root", 1, 50))
    root_bytes = single.total_bytes
    single.record(
        "session/updated", _sized_event("child", 1, 50), root_session_id="root"
    )
    assert single.total_bytes == root_bytes


@pytest.mark.asyncio
async def test_concurrent_root_switch_does_not_repopulate_discarded_replay_or_misattribute_child(
    tmp_path: Path, process_services: ProcessServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _open_conn(process_services) as (conn, _):
        first = await conn.client.request(
            "session/start",
            {
                "agentConfig": {
                    "cwd": str(tmp_path),
                    "autoApprove": True,
                    "headless": True,
                }
            },
        )
        old_id = first["state"]["session"]["id"]

        entered_start = asyncio.Event()
        release_start = asyncio.Event()
        original_start = conn.server._session_backend_host.start

        async def paused_start(*args: Any, **kwargs: Any) -> Any:
            entered_start.set()
            await release_start.wait()
            return await original_start(*args, **kwargs)

        monkeypatch.setattr(conn.server._session_backend_host, "start", paused_start)

        switch_task = asyncio.create_task(
            conn.client.request(
                "session/start",
                {
                    "agentConfig": {
                        "cwd": str(tmp_path),
                        "autoApprove": True,
                        "headless": True,
                    }
                },
            )
        )
        await asyncio.wait_for(entered_start.wait(), _WAIT_S)

        # While the new session/start is paused mid-attachment, old root emits
        # a real rename notification and a child notification into the queue.
        old_root = conn.server._root
        assert old_root is not None
        await conn.client.request(
            "session/rename", {"sessionId": old_id, "title": "Late Rename"}
        )
        await conn.server._route_notification(
            "session/updated",
            _update_event("old-child", 1),
            child_session=True,
            source_root=old_root,
            source_root_id=old_id,
        )

        release_start.set()
        second = await asyncio.wait_for(switch_task, _WAIT_S)
        new_id = second["state"]["session"]["id"]
        assert new_id != old_id

        # Late events from the superseded forwarder (even after self._root switched)
        # cannot repopulate the discarded root or misattribute children.
        await conn.server._route_notification(
            "session/updated",
            _update_event(old_id, 1004),
            source_root=old_root,
            source_root_id=old_id,
        )
        await conn.server._route_notification(
            "session/updated",
            _update_event("late-old-child", 2),
            child_session=True,
            source_root=old_root,
            source_root_id=old_id,
        )

        # Old root's replay buffer and its children must remain discarded (not
        # repopulated by pending flush or late forwarder), while new_id is active.
        for discarded_id in (old_id, "old-child", "late-old-child"):
            discarded_batch = validate_wire(
                EventBatch,
                await conn.client.request(
                    "events/read", {"filters": {"sessionIds": [discarded_id]}}
                ),
            )
            assert discarded_batch.events == []
        new_batch = validate_wire(
            EventBatch,
            await conn.client.request(
                "events/read", {"filters": {"sessionIds": [new_id]}}
            ),
        )
        assert all(e.session_id == new_id for e in new_batch.events)


@pytest.mark.asyncio
async def test_side_notifications_do_not_collide_with_canonical_replay_sequence(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    async with _open_conn(process_services) as (conn, _):
        started = await conn.client.request(
            "session/start",
            {
                "agentConfig": {
                    "cwd": str(tmp_path),
                    "autoApprove": True,
                    "headless": True,
                }
            },
        )
        sid = started["state"]["session"]["id"]
        watermark = started["state"]["eventId"]

        # Host fallback _notify assigns an independent sequence ID for side
        # notifications not on the backend stream; it must not enter replay or
        # cause the canonical session/updated(1) to be dropped as a duplicate.
        await conn.server._notify(
            "subscriptions/updated",
            SubscriptionsUpdatedParams(
                event_id=0,
                session_id=sid,
                emitted_at=now_ms(),
                available=True,
                subscriptions=[],
            ),
        )
        await conn.wait_for("subscriptions/updated", 1)

        await conn.client.request(
            "session/rename", {"sessionId": sid, "title": "Canonical Rename"}
        )
        await conn.wait_for("session/updated", 1)

        replayed = validate_wire(
            EventBatch,
            await conn.client.request("events/read", {"afterEventId": watermark}),
        )
        assert any(e.method == "session/updated" for e in replayed.events)
        assert all(e.method != "subscriptions/updated" for e in replayed.events)


@pytest.mark.asyncio
async def test_events_read_succeeds_immediately_after_attach_reply_while_flush_pauses(
    tmp_path: Path, process_services: ProcessServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _open_conn(process_services) as (conn, _):
        send_started = asyncio.Event()
        release_send = asyncio.Event()
        original_send = conn.server._send_notification

        async def paused_send(method: str, params: Any) -> None:
            if method == "session/updated":
                send_started.set()
                await release_send.wait()
            await original_send(method, params)

        original_activate = conn.server._activate_backend

        async def activate_and_queue(*args: Any, **kwargs: Any) -> Any:
            snapshot = await original_activate(*args, **kwargs)
            assert conn.server._root is not None
            await conn.server._route_notification(
                "session/updated",
                _update_event(snapshot.state.session.id, snapshot.last_event_id + 1),
                source_root=conn.server._root,
                source_root_id=snapshot.state.session.id,
            )
            return snapshot

        monkeypatch.setattr(conn.server, "_send_notification", paused_send)
        monkeypatch.setattr(conn.server, "_activate_backend", activate_and_queue)

        started = await conn.client.request(
            "session/start",
            {
                "agentConfig": {
                    "cwd": str(tmp_path),
                    "autoApprove": True,
                    "headless": True,
                }
            },
        )
        watermark = started["state"]["eventId"]
        await asyncio.wait_for(send_started.wait(), _WAIT_S)

        # Even while _finish_attachment is paused sending the queued notification,
        # events/read with the returned watermark must succeed immediately.
        replayed = validate_wire(
            EventBatch,
            await conn.client.request("events/read", {"afterEventId": watermark}),
        )
        assert [e.event_id for e in replayed.events] == [watermark + 1]

        release_send.set()


@pytest.mark.asyncio
async def test_events_read_succeeds_before_finish_attachment_starts(
    tmp_path: Path, process_services: ProcessServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _open_conn(process_services) as (conn, _):
        finish_entered = asyncio.Event()
        release_finish = asyncio.Event()
        original_finish = conn.server._finish_attachment
        original_activate = conn.server._activate_backend

        async def activate_and_queue(*args: Any, **kwargs: Any) -> Any:
            snapshot = await original_activate(*args, **kwargs)
            assert conn.server._root is not None
            await conn.server._route_notification(
                "session/updated",
                _update_event(snapshot.state.session.id, snapshot.last_event_id + 1),
                source_root=conn.server._root,
                source_root_id=snapshot.state.session.id,
            )
            return snapshot

        async def paused_finish(attached: bool) -> None:
            finish_entered.set()
            await release_finish.wait()
            await original_finish(attached)

        monkeypatch.setattr(conn.server, "_activate_backend", activate_and_queue)
        monkeypatch.setattr(conn.server, "_finish_attachment", paused_finish)

        started = await conn.client.request(
            "session/start",
            {
                "agentConfig": {
                    "cwd": str(tmp_path),
                    "autoApprove": True,
                    "headless": True,
                }
            },
        )
        watermark = started["state"]["eventId"]
        await asyncio.wait_for(finish_entered.wait(), _WAIT_S)

        # Before _finish_attachment executes a single line, the attach response
        # has already been sent and immediate events/read must not fail with
        # invalid_params.
        replayed = validate_wire(
            EventBatch,
            await conn.client.request("events/read", {"afterEventId": watermark}),
        )
        assert [e.event_id for e in replayed.events] == [watermark + 1]

        release_finish.set()
