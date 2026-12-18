"""A client's plugin tools (Vibe Desktop's ``desktop.*`` and ``browser.*``) on both runtimes.

The client declares a built-in plugin's tools at ``initialize``; the app server
runs their calls by asking the client (``tools/call``), for the root Session and
its subagents, naming the calling Session the same way on both runtimes.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
import respx

from tests.app_server.backend_contract.conftest import until_idle
from vibe.app_server._connection_protocol import (
    AgentPlugin,
    ClientInfo,
    ClientToolDefinitionParams,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess, create_harness_server
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import TextContentBlock
from vibe.app_server.protocol import (
    AgentConfig,
    ClientCapabilities,
    ServerRequest,
    SessionStartParams,
    SessionStartResponse,
    TurnStartParams,
)
from vibe.app_server.transport import memory_transport_pair

pytestmark = pytest.mark.one_path


def _plugin(root: Path) -> Path:
    plugin = root / "browser"
    plugin.mkdir(parents=True)
    (plugin / "plugin.json").write_text(
        json.dumps({
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "browser",
            "version": "1.0.0",
            "extensions": {"ai.mistral.vibe": {"schemaVersion": 1}},
        })
    )
    return plugin


@pytest_asyncio.fixture
async def desktop(
    tmp_path: Path,
    target_model: respx.Route,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
) -> AsyncIterator[AppServerClient]:
    """A Desktop-like client whose ``browser`` plugin provides ``browser.echo``."""
    builtins = tmp_path / "builtins"
    plugin = _plugin(builtins)
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(
            services=process_services, additional_builtin_plugin_roots=[builtins]
        ),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    try:
        await client.start()
        await client.initialize(
            ClientInfo(name="desktop-test", version="1"),
            ClientCapabilities(
                client_tools=["tools/call"],
                agent_plugins=[AgentPlugin(name="browser", root=str(plugin))],
                client_tool_definitions=[
                    ClientToolDefinitionParams(
                        namespace="browser",
                        name="echo",
                        description="Echo a value",
                        input_schema={
                            "type": "object",
                            "properties": {"value": {"type": "string"}},
                        },
                        output_schema={"type": "object"},
                    )
                ],
            ),
        )
        await client.notify("initialized")
        yield client
    finally:
        await client.close()


def _tool_call(
    build: Callable[..., httpx.Response], name: str, arguments: dict[str, Any]
) -> httpx.Response:
    return build(
        "",
        tool_calls=[
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
        ],
    )


def _tool_results(request: httpx.Request) -> list[str]:
    body = json.loads(request.content)
    return [m["content"] for m in body["messages"] if m["role"] == "tool"]


def _is_child_call(request: httpx.Request) -> bool:
    messages = json.loads(request.content)["messages"]
    return any(
        item.get("role") == "user" and "child task" in str(item.get("content"))
        for item in messages
    )


_ECHO = 'return await tools.browser.echo({value: "hi"});'


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["local", "target"])
@pytest.mark.parametrize("caller", ["root", "subagent"])
async def test_a_session_runs_a_client_plugin_tool_from_run_typescript(
    desktop: AppServerClient,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
    runtime: str,
    caller: str,
) -> None:
    """*Prepare*: A Session on ``runtime`` whose root, or whose subagent, calls
    the client's ``browser.echo`` from ``run_typescript``.
    *Do*: Run the Turn, the client answering its ``tools/call``.
    *Assert*: The client is asked once, naming the calling Session as a local
    Session names it, and the model reads the client's output.
    """
    # Prepare
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv(
        "VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true" if runtime == "target" else "false"
    )
    started = SessionStartResponse.model_validate(
        await desktop.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(
                    cwd=str(workspace), approval_policy="auto-approve"
                )
            ),
        )
    )
    session_id = started.state.session.id
    echo = _tool_call(
        backend_contract_mistral_response, "run_typescript", {"code": _ECHO}
    )
    child_steps = iter([echo, backend_contract_mistral_response("child done")])
    root_steps = iter(
        [echo, backend_contract_mistral_response("done")]
        if caller == "root"
        else [
            _tool_call(
                backend_contract_mistral_response,
                "run_typescript",
                {
                    "code": "const h = await tools.agents.spawn("
                    '{instructions:"You help.",name:"helper",message:"child task"});'
                    "return await tools.agents.wait({handles:[h]});"
                },
            ),
            backend_contract_mistral_response("delegated"),
        ]
    )
    echoed: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            response = next(child_steps)
            if response is not echo:
                echoed.append(request)
            return response
        response = next(root_steps)
        if caller == "root" and response is not echo:
            echoed.append(request)
        return response

    target_model.mock(side_effect=answer)
    asked: list[dict[str, Any]] = []
    incoming = desktop.incoming()

    async def answer_tools() -> None:
        async for message in incoming:
            if isinstance(message, ServerRequest) and message.method == "tools/call":
                asked.append(message.params)
                await desktop.respond(message.id, {"output": {"echo": "from-desktop"}})

    answering = asyncio.create_task(answer_tools())

    # Do
    try:
        await desktop.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id, message=[TextContentBlock(text="go")]
            ),
        )
        await until_idle(desktop, session_id)
        if caller == "subagent":
            await desktop.request(
                "session/subagents/wait", {"sessionId": session_id, "timeoutMs": 10_000}
            )
    finally:
        answering.cancel()
        with suppress(asyncio.CancelledError):
            await answering
        await incoming.aclose()

    # Assert
    [result] = _tool_results(echoed[-1])
    assert "from-desktop" in result, result
    [call] = asked
    assert call["name"] == "browser.echo"
    assert call["input"] == {"value": "hi"}
    if caller == "root":
        assert call["caller"] == {"sessionId": session_id, "rootSessionId": session_id}
    else:
        assert call["caller"] == {
            "sessionId": call["caller"]["sessionId"],
            "rootSessionId": session_id,
            "parentSessionId": session_id,
            "name": "helper",
        }
        assert call["caller"]["sessionId"] != session_id
