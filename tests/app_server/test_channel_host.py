"""A ``ChannelHost`` serves a channel from a plain JSON-RPC transport, with no
multiplexed framing, and closes the process's services in order.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import threading
import time

import pytest

from vibe.app_server import _channel_host
from vibe.app_server._channel_host import ChannelHost
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._turns_in_flight_peers import APP_SERVERS
from vibe.app_server.client import AppServerClient
from vibe.app_server.transport import memory_transport_pair
from vibe.core.git import repo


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
        repo, "import_git_python", lambda: git_released.wait(timeout=10)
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
@pytest.mark.usefixtures("config_dir")
async def test_a_peers_start_cancelled_from_inside_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """*Prepare*: Answering other app-server processes fails to start with a
        ``CancelledError`` that no one outside asked for.
    *Do*: Open the channel host.
    *Assert*: It opens, and the failed start is logged, not swallowed.
    """
    # Prepare
    services = ProcessServices.create()

    async def cancelled_inside() -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(services.turns_in_flight_peers, "start", cancelled_inside)
    monkeypatch.setattr(repo, "import_git_python", lambda: None)
    try:
        # Do
        with caplog.at_level(logging.ERROR, logger="vibe"):
            async with ChannelHost(services, additional_builtin_plugin_roots=()):
                pass

        # Assert: it opened, and
        assert "Could not answer other app-server processes: cancelled" in caplog.text
    finally:
        await services.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("config_dir")
async def test_a_peers_start_that_fails_is_logged_and_serving_goes_on(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """*Prepare*: Answering other app-server processes fails to start with an
        error.
    *Do*: Open the channel host and serve a client's channel.
    *Assert*: The failed start is logged with its error, and the channel is
        served as usual.
    """
    # Prepare
    services = ProcessServices.create()

    async def failing() -> None:
        raise RuntimeError("registry unwritable")

    monkeypatch.setattr(services.turns_in_flight_peers, "start", failing)
    monkeypatch.setattr(repo, "import_git_python", lambda: None)
    try:
        # Do
        with caplog.at_level(logging.ERROR, logger="vibe"):
            async with ChannelHost(
                services, additional_builtin_plugin_roots=()
            ) as host:
                client_side, server_side = memory_transport_pair()
                served: list[str | None] = []

                async def serve() -> None:
                    served.append(await host.serve(server_side, channel_id="1"))

                client = AppServerClient(client_side, run_peer=serve)
                initialized = await client.request(
                    "initialize",
                    {"clientInfo": {"name": "channel-host-test", "version": "1"}},
                )
                await client.close()

        # Assert
        failures = [
            record
            for record in caplog.records
            if record.getMessage() == "Could not answer other app-server processes"
        ]
        assert [str(record.exc_info[1]) for record in failures if record.exc_info] == [
            "registry unwritable"
        ]
        assert initialized
        assert served == [None]
    finally:
        await services.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("config_dir")
async def test_a_peers_start_cancelled_from_outside_is_not_logged_and_propagates(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """*Prepare*: Answering other app-server processes takes long to start.
    *Do*: Cancel the opening of the channel host from outside, as a shutdown
        does.
    *Assert*: The start itself ends cancelled, the cancellation reaches the
        caller, and nothing is logged as a failed start.
    """
    # Prepare
    services = ProcessServices.create()
    starting = asyncio.Event()
    start_tasks: list[asyncio.Task[object]] = []

    async def slow() -> None:
        task = asyncio.current_task()
        assert task is not None
        start_tasks.append(task)
        starting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(services.turns_in_flight_peers, "start", slow)
    monkeypatch.setattr(repo, "import_git_python", lambda: None)
    host = ChannelHost(services, additional_builtin_plugin_roots=())
    try:
        with caplog.at_level(logging.ERROR, logger="vibe"):
            opening = asyncio.create_task(host.__aenter__())
            await starting.wait()

            # Do
            opening.cancel()
            with pytest.raises(asyncio.CancelledError):
                await opening

        # Assert
        assert [task.cancelled() for task in start_tasks] == [True]
        assert "Could not answer other app-server processes" not in caplog.text
    finally:
        await services.close()
