from __future__ import annotations

import asyncio
from contextlib import suppress
from functools import partial
import logging
from pathlib import Path
from typing import Any

import pytest

from vibe.app_server import server as server_module
from vibe.app_server._connection_protocol import ClientCapabilities, ClientInfo
from vibe.app_server._execution import cancel_tasks
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess, create_harness_server
from vibe.app_server.client import AppServerClient
from vibe.app_server.transport import memory_transport_pair


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config")
async def test_session_stop_succeeds_and_reports_a_request_that_ignores_its_cancel(
    tmp_path: Path,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(
        server_module, "cancel_tasks", partial(cancel_tasks, timeout=0.2)
    )
    reported: list[tuple[BaseException, dict[str, Any]]] = []
    monkeypatch.setattr(
        server_module,
        "capture_sentry_exception",
        lambda exc, **kwargs: reported.append((exc, kwargs)),
    )
    client_transport, server_transport = memory_transport_pair()
    harness = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=harness.serve)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def interrupt_ignoring_cancellation(_params: object) -> object:
        entered.set()
        while not release.is_set():
            with suppress(asyncio.CancelledError):
                await release.wait()
        raise asyncio.CancelledError

    interrupting: asyncio.Task[Any] | None = None
    try:
        await client.initialize(
            ClientInfo(name="stuck-stop", version="1"), ClientCapabilities()
        )
        await client.notify("initialized")
        started = await client.request(
            "session/start",
            {"agentConfig": {"cwd": str(tmp_path), "autoApprove": True}},
        )
        session_id = started["state"]["session"]["id"]
        monkeypatch.setattr(
            harness._server._root, "interrupt_turn", interrupt_ignoring_cancellation
        )
        interrupting = asyncio.create_task(
            client.request(
                "turn/interrupt", {"sessionId": session_id, "expectedTurnId": "turn"}
            )
        )
        async with asyncio.timeout(10):
            await entered.wait()

        with caplog.at_level(logging.WARNING, logger="vibe"):
            async with asyncio.timeout(10):
                await client.request("session/stop", {"sessionId": session_id})
    finally:
        release.set()
        if interrupting is not None:
            interrupting.cancel()
            with suppress(BaseException):
                await interrupting
        await client.close()

    [(error, report)] = reported
    assert isinstance(error, TimeoutError)
    assert "interrupt_ignoring_cancellation" in str(error)
    assert any(
        "interrupt_ignoring_cancellation" in pending
        for pending in report["extras"]["pending_tasks"]
    )
    assert any(
        record.levelno == logging.WARNING
        and "interrupt_ignoring_cancellation" in record.getMessage()
        for record in caplog.records
    )
