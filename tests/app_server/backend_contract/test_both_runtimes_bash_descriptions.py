"""Shell tool ``description`` parity across the local and target runtimes."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
import json
from pathlib import Path
import tomllib
from typing import Any

import httpx
import pytest
import respx
import tomli_w

from tests.app_server.backend_contract.conftest import (
    connect_backend_contract_client,
    stop_session,
    until_idle,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import TextContentBlock
from vibe.app_server.protocol import (
    AgentConfig,
    ClientCapabilities,
    SessionOptions,
    SessionResumeParams,
    SessionStartParams,
    SessionStartResponse,
    TurnStartParams,
)

pytestmark = [
    pytest.mark.one_path,
    pytest.mark.usefixtures("backend_contract_persistent_config"),
]

_OPT_IN = "VIBE_EXPERIMENTAL_TARGET_RUNTIME"
_SHELL_TOOLS = frozenset({"bash", "git_bash", "powershell"})


@asynccontextmanager
async def _client(process_services: ProcessServices) -> AsyncIterator[AppServerClient]:
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )
    try:
        yield client
    finally:
        await client.close()


def _set_bash_descriptions(config_dir: Path, enabled: bool | None) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    if enabled is None:
        config.pop("experimental_enable_bash_descriptions", None)
    else:
        config["experimental_enable_bash_descriptions"] = enabled
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


def _shell_tool(request: httpx.Request) -> tuple[str, dict[str, Any]]:
    tools = json.loads(request.content)["tools"]
    (shell,) = [tool for tool in tools if tool["function"]["name"] in _SHELL_TOOLS]
    name = shell["function"]["name"]
    properties = shell["function"]["parameters"]["properties"]
    assert isinstance(name, str) and isinstance(properties, dict)
    return name, properties


async def _start(client: AppServerClient, workspace: Path) -> str:
    started = SessionStartResponse.model_validate(
        await client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(cwd=str(workspace), auto_approve=True)
            ),
        )
    )
    return started.state.session.id


async def _run_turn(client: AppServerClient, session_id: str, text: str) -> None:
    await client.request(
        "turn/start",
        TurnStartParams(session_id=session_id, message=[TextContentBlock(text=text)]),
    )
    await until_idle(client, session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["local", "target"])
@pytest.mark.parametrize(
    ("enabled", "expected"), [(None, True), (False, False), (True, True)]
)
async def test_bash_descriptions_default_on_and_follow_config(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    runtime: str,
    enabled: bool | None,
    expected: bool,
) -> None:
    """*Prepare*: A config with `experimental_enable_bash_descriptions` unset, off, or on.
    *Do*: Start a Session on the local or target runtime, inspect the shell tool schema, and execute a described shell call when enabled.
    *Assert*: Both runtimes expose `description` by default, follow explicit config, and execute described shell calls end-to-end.
    """
    monkeypatch.setenv(_OPT_IN, "true" if runtime == "target" else "false")
    _set_bash_descriptions(config_dir, enabled)
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    calls = 0

    def _reply(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if expected and calls == 1:
            shell_name, _ = _shell_tool(request)
            return backend_contract_mistral_response(
                "",
                tool_calls=[
                    {
                        "id": "call_bash_desc",
                        "type": "function",
                        "function": {
                            "name": shell_name,
                            "arguments": json.dumps({
                                "command": "echo bash-desc-ok",
                                "description": "Print marker",
                            }),
                        },
                    }
                ],
            )
        return backend_contract_mistral_response("done")

    target_model.mock(side_effect=_reply)

    async with _client(process_services) as client:
        sid = await _start(client, workspace)
        await _run_turn(client, sid, "run check")

    _, properties = _shell_tool(target_model.calls[0].request)
    assert ("description" in properties) is expected
    if expected:
        messages = json.loads(target_model.calls[-1].request.content)["messages"]
        tool_messages = [m for m in messages if m.get("role") == "tool"]
        assert tool_messages
        assert "bash-desc-ok" in str(tool_messages[-1]["content"])


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["local", "target"])
async def test_bash_descriptions_adopt_config_on_reopen(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    runtime: str,
) -> None:
    """*Prepare*: A Session saved with `experimental_enable_bash_descriptions = false` on the local or target runtime.
    *Do*: Enable the setting, reopen the Session in a fresh app server, and run another turn.
    *Assert*: Both runtimes adopt the updated setting and expose `description` on the shell tool.
    """
    monkeypatch.setenv(_OPT_IN, "true" if runtime == "target" else "false")
    _set_bash_descriptions(config_dir, False)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target_model.mock(return_value=backend_contract_mistral_response("done"))

    async with _client(process_services) as client:
        sid = await _start(client, workspace)
        await _run_turn(client, sid, "first")
        await stop_session(client, sid)

    _, first_properties = _shell_tool(target_model.calls[-1].request)
    assert "description" not in first_properties

    _set_bash_descriptions(config_dir, True)
    async with _client(process_services) as client:
        await client.request("session/resume", SessionResumeParams(session_id=sid))
        await _run_turn(client, sid, "second")

    _, resumed_properties = _shell_tool(target_model.calls[-1].request)
    assert "description" in resumed_properties
