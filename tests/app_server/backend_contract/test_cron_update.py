from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path

import httpx
import pytest
import respx

from tests.app_server.backend_contract.conftest import connect_backend_contract_host
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.protocol import ClientCapabilities, SessionOptions
from vibe.core.telemetry.send import TelemetryClient


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_cron_update_and_rpc_share_the_live_loop_store(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        TelemetryClient,
        "send_telemetry_event",
        lambda _self, name, properties, **_kwargs: events.append((name, properties)),
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(
            cwd=str(tmp_path), enabled_tools=["cron"], auto_approve=True
        ),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        session = await connection.host.open_session()
        original = await session.resources.loops.create("10m", "original")
        rpc = await connection.client.request(
            "loops/update",
            {
                "sessionId": session.session_id,
                "loopId": original.id,
                "prompt": "RPC edit",
                "schedule": {"intervalSeconds": 600, "cron": None},
                "expectedPrompt": "original",
                "expectedSchedule": {"intervalSeconds": 600, "cron": None},
            },
        )
        backend_contract_mistral_api.mock(
            side_effect=[
                backend_contract_mistral_response(
                    "",
                    tool_calls=[
                        {
                            "id": "cron-update",
                            "index": 0,
                            "function": {
                                "name": "cron",
                                "arguments": json.dumps({
                                    "action": "update",
                                    "id": original.id,
                                    "schedule": {"interval_seconds": 120, "cron": None},
                                    # The loop as the agent last listed it.
                                    "expected_prompt": "RPC edit",
                                    "expected_schedule": {
                                        "interval_seconds": 600,
                                        "cron": None,
                                    },
                                }),
                            },
                        }
                    ],
                ),
                backend_contract_mistral_response("Updated the loop."),
            ]
        )

        _ = [event async for event in session.act("Change its schedule to two minutes")]

        [updated] = await session.resources.loops.list()
        assert updated.id == original.id
        assert updated.prompt == "RPC edit"
        assert updated.interval_seconds == 120
        assert updated.cron is None
        assert updated.next_fire_at != original.next_fire_at
        assert session.state.session.loops == [updated]
        retry = await connection.client.request(
            "loops/update",
            {
                "sessionId": session.session_id,
                "loopId": original.id,
                "prompt": "RPC edit",
                "interval": "120s",
                "expectedPrompt": "original",
                "expectedSchedule": {"intervalSeconds": 600, "cron": None},
            },
        )
        assert retry["loop"] == updated.model_dump(mode="json", by_alias=True)
        assert rpc["loop"]["prompt"] == "RPC edit"
        assert backend_contract_mistral_api.call_count == 2
        schedule_events = [
            props for name, props in events if name == "vibe.schedule.done"
        ]
        assert schedule_events == [
            {
                "source": "agent",
                "action": "update",
                "status": "success",
                "session_id": session.session_id,
            }
        ]
        tool_messages = json.loads(
            backend_contract_mistral_api.calls[-1].request.content
        )["messages"]
        assert any(
            message.get("role") == "tool" and "Updated loop" in str(message)
            for message in tool_messages
        )
    finally:
        await connection.host.close()
