"""A ``ChannelHost`` serves a channel from a plain JSON-RPC transport, with no
multiplexed framing, and closes the process's services in order.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import sys
import threading
import time

import pytest

from vibe.app_server import _channel_host
from vibe.app_server._channel_host import ChannelHost
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._turns_in_flight_peers import APP_SERVERS
from vibe.app_server.client import AppServerClient
from vibe.app_server.transport import memory_transport_pair


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config")
async def test_serves_a_session_over_a_plain_transport(tmp_path: Path) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    services = ProcessServices.create()
    try:
        async with ChannelHost(services, additional_builtin_plugin_roots=()) as host:
            client_side, server_side = memory_transport_pair()
            served: list[str | None] = []

            async def serve() -> None:
                served.append(await host.serve(server_side, channel_id="1"))

            client = AppServerClient(client_side, run_peer=serve)
            await client.request(
                "initialize",
                {"clientInfo": {"name": "channel-host-test", "version": "1"}},
            )
            await client.notify("initialized", {})
            started = await client.request(
                "session/start", {"agentConfig": {"cwd": str(tmp_path)}}
            )
            session_id = started["state"]["session"]["id"]
            stopped = await client.request("session/stop", {"sessionId": session_id})
            await client.close()

        assert stopped == {"closed": True}
        assert served == [None]
    finally:
        await services.close()


@pytest.mark.asyncio
async def test_closing_stops_answering_other_processes_before_closing_sessions(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = config_dir / APP_SERVERS
    services = ProcessServices.create()
    closed: list[str] = []
    peers, open_sessions = services.turns_in_flight_peers, services.open_sessions
    close_peers, close_sessions = peers.close, open_sessions.close

    async def peers_closing() -> None:
        closed.append("peers")
        await close_peers()

    async def sessions_closing() -> None:
        closed.append("sessions")
        await close_sessions()

    monkeypatch.setattr(peers, "close", peers_closing)
    monkeypatch.setattr(open_sessions, "close", sessions_closing)
    try:
        async with ChannelHost(services, additional_builtin_plugin_roots=()):
            assert list(registry.glob("*.json"))
        assert closed == ["peers", "sessions"]
        assert not list(registry.glob("*.json"))
    finally:
        await services.close()


@pytest.mark.usefixtures("config_dir")
def test_a_git_that_hangs_holds_up_neither_serving_nor_the_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    git_released = threading.Event()
    monkeypatch.setattr(
        _channel_host, "_import_git_python", lambda: git_released.wait(timeout=10)
    )
    monkeypatch.setattr(_channel_host, "_GIT_IMPORT_WAIT_SECONDS", 0.05)

    async def serve_and_stop() -> None:
        services = ProcessServices.create()
        try:
            async with ChannelHost(services, additional_builtin_plugin_roots=()):
                pass
        finally:
            await services.close()

    started = time.monotonic()
    try:
        asyncio.run(serve_and_stop())
        elapsed = time.monotonic() - started
    finally:
        git_released.set()

    assert elapsed < 5


@pytest.mark.asyncio
async def test_a_git_python_that_cannot_be_imported_is_logged_and_never_waited_out(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # ``None`` in ``sys.modules`` makes the module import raise ImportError.
    monkeypatch.setitem(sys.modules, "vibe.core.git.repo", None)

    with caplog.at_level(logging.WARNING, logger=_channel_host.__name__):
        await asyncio.wait_for(_channel_host._import_git_python_in_background(), 2)

    assert "Could not import GitPython before serving" in caplog.text


@pytest.mark.asyncio
async def test_an_import_that_raises_past_the_logger_still_ends_the_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def interrupted() -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(_channel_host, "_import_git_python", interrupted)
    monkeypatch.setattr(threading, "excepthook", lambda _args: None)

    await asyncio.wait_for(_channel_host._import_git_python_in_background(), 2)
