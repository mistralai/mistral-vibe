from __future__ import annotations

from collections.abc import Callable
import json

import httpx
from pydantic import JsonValue
import pytest
import respx

from tests.app_server.backend_contract.conftest import BackendContractConnection
from vibe.app_server._session_hosts import NO_SESSION_HOSTS
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
)
from vibe.app_server.session import AppServerSession
from vibe.core.telemetry.send import TelemetryClient


@pytest.mark.both_paths
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation", ["schedule", "schedule_cron", "update", "list", "cancel", "clear"]
)
@pytest.mark.parametrize("fail", [False, True])
async def test_agent_schedule_metrics_use_actual_call_not_widget_or_replay(
    backend_contract_session: AppServerSession,
    backend_contract_connection: BackendContractConnection,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    fail: bool,
    opened_backends: list[UnifiedHarnessBackendAdapter],
) -> None:
    events: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        TelemetryClient,
        "send_telemetry_event",
        lambda _self, name, properties, **_kwargs: events.append((name, properties)),
    )
    session = backend_contract_session
    loop = await session.resources.loops.create("30d", "PRIVATE widget prompt")
    arguments: dict[str, object] = {"action": operation}
    if operation == "schedule":
        arguments.update(interval_seconds=2592000, prompt="PRIVATE agent prompt")
    elif operation == "schedule_cron":
        arguments.update(cron="0 9 * * 1-5", prompt="PRIVATE agent prompt")
    elif operation == "update":
        arguments.update(
            id=loop.id,
            prompt="PRIVATE updated prompt",
            expected_prompt=loop.prompt,
            expected_schedule={
                "interval_seconds": loop.interval_seconds,
                "cron": loop.cron,
            },
        )
    elif operation == "cancel":
        arguments["id"] = loop.id
    if fail:
        if operation in {"schedule", "update"}:
            arguments["prompt"] = "/PRIVATE invalid prompt"
        elif operation == "schedule_cron":
            arguments["cron"] = "0 0 31 2 *"
        elif operation == "cancel":
            arguments["id"] = "missing"
        else:

            async def unavailable(*_args: object) -> None:
                raise OSError("PRIVATE disk error")

            store = opened_backends[0].cron_scheduler()
            monkeypatch.setattr(
                store, "list" if operation == "list" else "clear", unavailable
            )
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response(
                "",
                tool_calls=[
                    {
                        "id": "schedule-call",
                        "index": 0,
                        "function": {
                            "name": "cron",
                            "arguments": json.dumps(arguments),
                        },
                    }
                ],
            ),
            backend_contract_mistral_response("done"),
        ]
    )
    _ = [event async for event in session.act("Manage the loop")]
    await backend_contract_connection.client.request(
        "session/read", {"sessionId": session.session_id}
    )
    mapped = {
        "schedule": "create",
        "schedule_cron": "create",
        "update": "update",
        "list": "list",
        "cancel": "delete",
        "clear": "clear",
    }
    expected: dict[str, object] = {
        "source": "agent",
        "action": mapped[operation],
        "status": "error" if fail else "success",
        "session_id": session.session_id,
    }
    if fail:
        expected["error_type"] = "tool_failed"
    assert [props for name, props in events if name == "vibe.schedule.done"] == [
        expected
    ]
    assert any(name == "vibe.tool_call_finished" for name, _props in events)


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_child_schedule_call_is_scoped_to_child_telemetry(
    backend_contract_session: AppServerSession,
    opened_backends: list[UnifiedHarnessBackendAdapter],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.app_server._provided_tools import VibeProvidedTools
    from vibe.app_server._tool_calls import ToolCall
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendHostAdapter,
    )

    backend = opened_backends[0]
    store = await backend._child_loops("child-session")
    events: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        backend._telemetry,
        "send_telemetry_event",
        lambda name, properties: events.append((name, properties)),
    )
    host = object.__new__(UnifiedHarnessBackendHostAdapter)
    monkeypatch.setattr(host, "_adapter_of", lambda _id: backend)

    async def resolve(_id: str):
        return store

    execute = VibeProvidedTools().runner_factory(
        ".",
        max_todos=lambda: 10,
        scheduled_loops=resolve,
        cron_finished=host._record_cron_finished,
        session_hosts=NO_SESSION_HOSTS,
    )("child-session")
    for operation in ("list", "cancel"):
        arguments: dict[str, JsonValue] = (
            {"action": operation}
            if operation == "list"
            else {"action": operation, "id": "missing"}
        )
        await execute(
            ToolCall(
                invocation_id=operation,
                tool_call_id=operation,
                turn_id="child-turn",
                group="vibe",
                tool="cron",
                arguments=arguments,
            )
        )
    assert events == [
        (
            "vibe.schedule.done",
            {
                "source": "agent",
                "action": "list",
                "status": "success",
                "session_id": "child-session",
                "parent_session_id": backend.session_id,
            },
        ),
        (
            "vibe.schedule.done",
            {
                "source": "agent",
                "action": "delete",
                "status": "error",
                "error_type": "tool_failed",
                "session_id": "child-session",
                "parent_session_id": backend.session_id,
            },
        ),
    ]
