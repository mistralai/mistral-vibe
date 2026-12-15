from __future__ import annotations

import asyncio
from collections.abc import Iterator
import contextlib
import gc
from pathlib import Path
import time
from typing import Any
import weakref

import pytest

from vibe.app_server import _open_sessions
from vibe.app_server._open_sessions import OpenSessions
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._released_session_gc import ReleasedSessionCollector
from vibe.app_server._runtime import (
    HarnessProcess,
    HarnessServer,
    create_harness_server,
)
from vibe.app_server.multiplex import ChannelOpen, serve_multiplexed
from vibe.app_server.server import AppServer
from vibe.app_server.transport import JsonRpcTransport, memory_transport_pair


class _Collections:
    def __init__(self) -> None:
        self.at: list[float] = []

    def __call__(self) -> int:
        self.at.append(time.monotonic())
        return 0


class _Channel:
    def holding_owner(self) -> None:
        return None

    def held_root(self) -> None:
        return None


def _collector(
    collections: _Collections,
    *,
    quiet_s: float = 0.05,
    max_wait_s: float = 1.0,
    min_interval_s: float = 0.0,
    retry_s: float = 0.5,
) -> tuple[OpenSessions, ReleasedSessionCollector]:
    collector = ReleasedSessionCollector(
        collect=collections,
        quiet_s=quiet_s,
        max_wait_s=max_wait_s,
        min_interval_s=min_interval_s,
        retry_s=retry_s,
    )
    return OpenSessions(), collector


def _close_channel(sessions: OpenSessions) -> None:
    channel = _Channel()
    sessions.add_channel(channel)
    sessions.remove_channel(channel)


@pytest.mark.asyncio
async def test_channels_closed_together_share_one_collection_after_the_last() -> None:
    collections = _Collections()
    sessions, collector = _collector(collections, quiet_s=0.1)
    collector.start(sessions, runs_turn=lambda: False)

    last_close = 0.0
    for _ in range(5):
        _close_channel(sessions)
        last_close = time.monotonic()
        await asyncio.sleep(0.03)
    await asyncio.sleep(0.3)

    assert len(collections.at) == 1
    assert collections.at[0] >= last_close + 0.09
    collector.close()


@pytest.mark.asyncio
async def test_closes_that_keep_coming_do_not_put_the_collection_off_forever() -> None:
    collections = _Collections()
    sessions, collector = _collector(collections, quiet_s=0.1, max_wait_s=0.3)
    collector.start(sessions, runs_turn=lambda: False)
    first_close = time.monotonic()

    while time.monotonic() < first_close + 0.6:
        _close_channel(sessions)
        await asyncio.sleep(0.05)

    assert collections.at
    assert collections.at[0] < first_close + 0.4
    collector.close()


@pytest.mark.asyncio
async def test_it_waits_while_a_turn_runs_anywhere() -> None:
    collections = _Collections()
    sessions, collector = _collector(collections, retry_s=0.05)
    turn_running = True
    collector.start(sessions, runs_turn=lambda: turn_running)

    _close_channel(sessions)
    await asyncio.sleep(0.3)
    collected_during_turn = len(collections.at)
    turn_running = False
    await asyncio.sleep(0.2)

    assert collected_during_turn == 0
    assert len(collections.at) == 1
    collector.close()


@pytest.mark.asyncio
async def test_it_collects_at_most_once_per_interval() -> None:
    collections = _Collections()
    sessions, collector = _collector(collections, min_interval_s=0.5)
    collector.start(sessions, runs_turn=lambda: False)

    _close_channel(sessions)
    await asyncio.sleep(0.15)
    _close_channel(sessions)
    await asyncio.sleep(0.15)
    collected_soon = len(collections.at)
    await asyncio.sleep(0.5)

    assert collected_soon == 1
    assert len(collections.at) == 2
    assert collections.at[1] - collections.at[0] >= 0.49
    collector.close()


@pytest.mark.asyncio
async def test_a_closed_collector_neither_listens_nor_runs_a_pending_collection() -> (
    None
):
    collections = _Collections()
    sessions, collector = _collector(collections)
    collector.start(sessions, runs_turn=lambda: False)

    _close_channel(sessions)
    collector.close()
    _close_channel(sessions)
    await asyncio.sleep(0.2)

    assert collections.at == []


@pytest.mark.asyncio
async def test_an_unstarted_collector_ignores_closed_channels() -> None:
    collections = _Collections()
    sessions, _ = _collector(collections)

    _close_channel(sessions)
    await asyncio.sleep(0.2)

    assert collections.at == []


class _Parked:
    def __init__(self) -> None:
        self.running = True

    def keeps_running(self) -> bool:
        return self.running

    def runs_turn(self) -> bool:
        return self.running

    async def stop(self) -> None:
        pass

    def owner(self) -> None:
        return None

    def root(self) -> None:
        return None


@pytest.mark.asyncio
async def test_a_parked_session_that_stops_counts_as_released(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_open_sessions, "_PARK_POLL_S", 0.02)
    collections = _Collections()
    sessions, collector = _collector(collections, retry_s=0.02)
    collector.start(sessions)
    parked = _Parked()
    sessions.park("left", parked)

    # Do: its turn ends, so the park watcher stops it.
    await asyncio.sleep(0.1)
    parked.running = False
    await asyncio.sleep(0.3)

    # Assert: collected once it stopped, not while its turn ran.
    assert sessions.parked("left") is None
    assert len(collections.at) == 1
    collector.close()
    await sessions.close()


@contextlib.contextmanager
def _automatic_collection_off() -> Iterator[None]:
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


@pytest.mark.asyncio
async def test_a_closed_channel_s_server_is_freed_without_automatic_collection(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Its objects are in reference cycles: only a full collection frees them,
    # and with automatic collection off, only the collector runs one.
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    monkeypatch.setenv("TEST_FAKE_API_KEY", "test")
    (config_dir / "config.toml").write_text("""
active_model = "fake-model"
include_project_context = false
enable_connectors = false
[experiments]
enable = false
[telemetry]
enable = false
[[providers]]
name = "fake"
api_base = "http://127.0.0.1:1/v1"
api_key_env_var = "TEST_FAKE_API_KEY"
api_style = "openai"
[[models]]
name = "fake-model"
provider = "fake"
alias = "fake-model"
thinking = "off"
""")
    process_services.released_session_gc.start(process_services.open_sessions)
    client, transport = memory_transport_pair()
    references: list[weakref.ReferenceType[AppServer]] = []

    async def factory(
        channel: JsonRpcTransport, _options: ChannelOpen | None
    ) -> HarnessServer:
        server = await create_harness_server(
            channel,
            transport_kind="stdio",
            process=HarnessProcess(services=process_services),
            open_sessions=process_services.open_sessions,
        )
        references.append(weakref.ref(server._server))
        return server

    serving = asyncio.create_task(serve_multiplexed(transport, factory))
    incoming = client.messages()
    request_id = 0

    async def rpc(method: str, params: dict[str, Any]) -> dict[str, Any]:
        nonlocal request_id
        request_id += 1
        await client.send({
            "channelId": "1",
            "message": {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": params,
            },
        })
        async for frame in incoming:
            message = frame["message"]
            if message is not None and message.get("id") == request_id:
                assert "error" not in message, message
                return message["result"]
        raise AssertionError("Connection closed before responding")

    try:
        with _automatic_collection_off():
            await rpc("initialize", {"clientInfo": {"name": "gc-test", "version": "1"}})
            await client.send({
                "channelId": "1",
                "message": {"jsonrpc": "2.0", "method": "initialized", "params": {}},
            })
            started = await rpc(
                "session/start", {"agentConfig": {"cwd": str(tmp_path)}}
            )
            await rpc("session/stop", {"sessionId": started["state"]["session"]["id"]})
            async for frame in incoming:
                if frame["message"] is None:
                    break

            deadline = time.monotonic() + 5.0
            while references[0]() is not None and time.monotonic() < deadline:
                await asyncio.sleep(0.05)

            assert references[0]() is None
    finally:
        await client.close()
        await serving
