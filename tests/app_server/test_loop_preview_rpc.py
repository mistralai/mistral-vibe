from __future__ import annotations

from datetime import datetime
import time

import pytest

from tests.app_server._helpers import setup_client
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.protocol import AppServerResponseError, ProtocolErrorCode


@pytest.mark.asyncio
async def test_loop_preview_without_session_uses_machine_local_schedule(
    process_services: ProcessServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A passive channel can preview intervals and cron without opening a session."""
    now = datetime(2026, 1, 2, 10).timestamp()
    monkeypatch.setattr(time, "time", lambda: now)
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        assert await client.request(
            "loops/preview", {"schedule": {"intervalSeconds": 60, "cron": None}}
        ) == {"nextFireAt": now + 60}
        assert await client.request(
            "loops/preview",
            {"schedule": {"intervalSeconds": None, "cron": "0 11 * * *"}},
        ) == {"nextFireAt": datetime(2026, 1, 2, 11).timestamp()}
        for schedule in (
            {"intervalSeconds": 29, "cron": None},
            {"intervalSeconds": 365 * 86_400 + 1, "cron": None},
            {"intervalSeconds": 10**30, "cron": None},
            {"intervalSeconds": None, "cron": "0 0 31 2 *"},
            {"intervalSeconds": None, "cron": " "},
        ):
            with pytest.raises(AppServerResponseError) as error:
                await client.request("loops/preview", {"schedule": schedule})
            assert error.value.error.code is ProtocolErrorCode.INVALID_PARAMS
    finally:
        await client.close()
        await client_transport.close()
        await server_transport.close()
