from __future__ import annotations

import asyncio
import socket

import pytest

from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess, create_harness_server
from vibe.app_server.client import AppServerClient
from vibe.app_server.host import AppServerHost
from vibe.app_server.protocol import (
    AppServerResponseError,
    ClientCapabilities,
    ClientInfo,
    ProtocolErrorCode,
    ScheduledLoopSchedule,
)
from vibe.app_server.transport import StdioJsonRpcTransport


@pytest.mark.asyncio
@pytest.mark.parametrize("session_api", [False, True], ids=["direct", "session_api"])
async def test_root_loop_update_over_stdio(
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
    session_api: bool,
) -> None:
    """Real newline-delimited RPC accepts an edit and returns a meaningful conflict."""
    monkeypatch.setenv(
        "VIBE_EXPERIMENTAL_LOCAL_RUNTIME_SESSION_API",
        "true" if session_api else "false",
    )
    client_socket, server_socket = socket.socketpair()
    with (
        client_socket,
        server_socket,
        client_socket.makefile("rb", buffering=0) as client_reader,
        client_socket.makefile("wb") as client_writer,
        server_socket.makefile("rb", buffering=0) as server_reader,
        server_socket.makefile("wb") as server_writer,
    ):
        harness = await create_harness_server(
            StdioJsonRpcTransport(server_reader, server_writer),
            transport_kind="stdio",
            process=HarnessProcess(services=process_services),
        )
        serving = asyncio.create_task(harness.serve())
        client = AppServerClient(StdioJsonRpcTransport(client_reader, client_writer))
        host = await AppServerHost.connect(
            client,
            client_info=ClientInfo(name="loop-stdio-test", version="0"),
            capabilities=ClientCapabilities(),
        )
        try:
            preview_schedule = {"intervalSeconds": 1800, "cron": None}
            preview = await client.request(
                "loops/preview", {"schedule": preview_schedule}
            )
            assert preview["nextFireAt"] > 0
            session = await host.open_session()
            loop = await session.resources.loops.create("10m", "original")
            assert (
                await session.resources.loops.preview(
                    ScheduledLoopSchedule(interval_seconds=None, cron="0 9 * * 1-5")
                )
                > 0
            )
            assert await session.resources.loops.list() == [loop]
            ten_minutes = ScheduledLoopSchedule(interval_seconds=600, cron=None)
            updated = await session.resources.loops.update(
                loop.id,
                "edited",
                schedule=ten_minutes,
                expected_prompt="original",
                expected_schedule=ten_minutes,
            )
            assert updated == loop.model_copy(update={"prompt": "edited"})
            assert (
                await session.resources.loops.update(
                    loop.id,
                    "edited",
                    schedule=ten_minutes,
                    expected_prompt="original",
                    expected_schedule=ten_minutes,
                )
                == updated
            )
            with pytest.raises(AppServerResponseError) as exc_info:
                await session.resources.loops.update(
                    loop.id,
                    "stale edit",
                    schedule=ten_minutes,
                    expected_prompt="original",
                    expected_schedule=ten_minutes,
                )
            assert exc_info.value.error.code is ProtocolErrorCode.CONFLICT
            assert "Reload before editing" in exc_info.value.error.message
            original_schedule = {"intervalSeconds": 600, "cron": None}
            cron_schedule = {"intervalSeconds": None, "cron": "0 9 * * 1-5"}
            params = {
                "sessionId": session.session_id,
                "loopId": loop.id,
                "prompt": "scheduled edit",
                "expectedPrompt": "edited",
                "schedule": cron_schedule,
                "expectedSchedule": original_schedule,
            }
            result = await client.request("loops/update", params)
            changed = result["loop"]
            assert changed["id"] == loop.id
            assert changed["prompt"] == "scheduled edit"
            assert changed["cron"] == "0 9 * * 1-5"
            assert changed["intervalSeconds"] is None
            assert await client.request("loops/update", params) == result
            with pytest.raises(AppServerResponseError) as stale:
                await client.request("loops/update", {**params, "prompt": "stale"})
            assert stale.value.error.code is ProtocolErrorCode.CONFLICT
            switched = await session.resources.loops.update(
                loop.id,
                "interval edit",
                schedule=ScheduledLoopSchedule(interval_seconds=1800, cron=None),
                expected_prompt="scheduled edit",
                expected_schedule=ScheduledLoopSchedule(
                    interval_seconds=None, cron="0 9 * * 1-5"
                ),
            )
            assert switched.interval_seconds == 1800
            assert switched.cron is None
            assert switched.next_fire_at != changed["nextFireAt"]
            await session.close()
        finally:
            client_socket.shutdown(socket.SHUT_WR)
            await client.close()
            await serving
