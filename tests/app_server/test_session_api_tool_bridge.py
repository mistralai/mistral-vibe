"""The tool bridge's life with its Session, on a real adapter on the Session API path."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from mistralai_vibe_local_harness.protocol import (
    RustCompletionResult,
    RustCompletionSucceededEvent,
    RustTextContentBlock,
    RustTokenUsage,
)
from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    ToolDefinition,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    ConfigReadParams,
    ConfigReadResponse,
)
from mistralai_vibe_local_harness.vibe import _local_actions
from tests.app_server._session_api_harness import api_adapter, api_transport
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
)
from vibe.app_server.models import TextContentBlock
from vibe.app_server.protocol import TurnStartParams

USAGE = RustTokenUsage(input_tokens=10, output_tokens=5, total_tokens=15)

_EXTRA = ToolDefinition(
    namespace="sandbox",
    name="echo",
    description="Echo the input.",
    input_schema={"type": "object"},
    model_access="direct",
)


def _waiting_model(release: asyncio.Event) -> Any:
    async def execute_completion(
        action: Any, *_args: Any, **_kwargs: Any
    ) -> RustCompletionSucceededEvent:
        await release.wait()
        return RustCompletionSucceededEvent(
            action_id=action.action_id,
            result=RustCompletionResult(
                parts=[RustTextContentBlock(text="done")],
                finish_reason="stop",
                usage=USAGE,
            ),
        )

    return execute_completion


async def _declared_names(adapter: UnifiedHarnessBackendAdapter) -> set[str]:
    read = await api_transport(adapter).request(
        "app_server/session/config/read",
        ConfigReadParams(session_id=adapter.session_id),
        ConfigReadResponse,
    )
    return {f"{tool.namespace}.{tool.name}" for tool in read.config.tools}


@pytest.mark.asyncio
async def test_closing_a_session_stops_following_its_tool_calls(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    """*Prepare*: A session on the Session API path, which follows its tool calls.
    *Do*: Close the session.
    *Assert*: The task following the tool calls is over once the close returns.
    """
    # Prepare
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        api_path = adapter._api_path
        assert api_path is not None
        pump = api_path._pump
        assert pump is not None and not pump.done()

        # Do
        await adapter.shutdown()

        # Assert
        assert pump.done()
        assert api_path._pump is None


@pytest.mark.asyncio
async def test_tools_that_change_during_a_turn_are_declared_when_it_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A session whose Turn waits on its model.
    *Do*: Change the app server's tools during the Turn, then let it end.
    *Assert*: The runtime refuses the write while the Turn runs, so the tools
    are not declared then; they are declared once the Turn ends.
    """
    # Prepare
    release = asyncio.Event()
    monkeypatch.setattr(_local_actions, "execute_completion", _waiting_model(release))
    with_extra = False
    definitions = UnifiedHarnessBackendAdapter._app_server_tool_definitions

    def changing(self: UnifiedHarnessBackendAdapter) -> list[ToolDefinition]:
        return [*definitions(self), *([_EXTRA] if with_extra else [])]

    monkeypatch.setattr(
        UnifiedHarnessBackendAdapter, "_app_server_tool_definitions", changing
    )
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        await adapter.start_turn(
            TurnStartParams(
                session_id=adapter.session_id, message=[TextContentBlock(text="Go")]
            )
        )

        # Do
        with_extra = True
        await adapter._sync_app_server_tools()
        during_turn = await _declared_names(adapter)
        release.set()
        declared: set[str] = set()
        async with asyncio.timeout(5):
            while "sandbox.echo" not in declared:
                await asyncio.sleep(0.02)
                declared = await _declared_names(adapter)

    # Assert
    assert "sandbox.echo" not in during_turn
    assert "sandbox.echo" in declared
