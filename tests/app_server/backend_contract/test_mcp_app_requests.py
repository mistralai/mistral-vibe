"""An MCP App's requests through the app server, against a real MCP server."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tomllib
from typing import Any

import httpx
import pytest
import pytest_asyncio

if sys.platform == "win32":
    pytest.skip("the plugin's server is a shell script", allow_module_level=True)
import respx
import tomli_w

from tests.app_server.backend_contract.conftest import (
    SESSION_API_SWITCH,
    BackendContractConnection,
    connect_backend_contract_host,
    wait_for_background_integrations,
)
from tests.stubs import fake_mcp_app_server, fake_mcp_stdio_server
from vibe.app_server._model import validate_wire
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.events import ServerWarning
from vibe.app_server.models import (
    GenericEffectDetail,
    HookNoticeDetail,
    McpServerAppReference,
    PublicEffectEntry,
    PublicNoticeEntry,
    TextContentBlock,
)
from vibe.app_server.protocol import (
    AppServerResponseError,
    ClientCapabilities,
    ConnectionEnvironment,
    McpAppCallToolResponse,
    McpAppPluginSource,
    McpAppReadResourceResponse,
    McpAppServerSource,
    ServerRequest,
    SessionForkParams,
    SessionForkResponse,
    SessionOptions,
    SessionReadParams,
    SessionReadResponse,
    TurnStartParams,
)
from vibe.app_server.session import AppServerSession

# The direct path and the Session API path both serve these methods.
pytestmark = pytest.mark.both_paths

_PLUGIN = "chart-kit"
_SERVER = "charts"


def _install_plugin(plugins_dir: Path, calls: Path) -> Path:
    root = plugins_dir / _PLUGIN
    root.mkdir(parents=True)
    (root / "plugin.json").write_text(
        json.dumps({
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": _PLUGIN,
            "version": "1.0.0",
        }),
        encoding="utf-8",
    )
    # A plugin's stdio command is a bare executable or one inside the plugin.
    serve = root / "serve"
    serve.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{fake_mcp_app_server.__file__}" '
        f'"{calls}"\n',
        encoding="utf-8",
    )
    serve.chmod(0o755)
    (root / "mcp.json").write_text(
        json.dumps({
            "$schema": "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json",
            "mcpServers": {
                _SERVER: {"type": "stdio", "command": "./serve", "cwd": "./"}
            },
        }),
        encoding="utf-8",
    )
    return root


class _Running:
    def __init__(
        self,
        connection: BackendContractConnection,
        session: AppServerSession,
        root: Path,
        calls: Path,
    ) -> None:
        self.connection = connection
        self.session = session
        self.root = root
        self.calls = calls

    async def request(self, method: str, **params: Any) -> dict[str, Any]:
        return await self.connection.client.request(
            method, {"sessionId": self.session.session_id, **params}
        )

    def server_calls(self) -> list[str]:
        if not self.calls.exists():
            return []
        lines = self.calls.read_text(encoding="utf-8").splitlines()
        return [json.loads(line)["name"] for line in lines]


@asynccontextmanager
async def _session(
    workdir: Path,
    root: Path,
    calls: Path,
    process_services: ProcessServices,
    environment: ConnectionEnvironment | None = None,
) -> AsyncIterator[_Running]:
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(workdir), trust_workspace=True),
        capabilities=ClientCapabilities(),
        process_services=process_services,
        environment=environment,
    )
    session = await connection.host.open_session()
    try:
        await session.resources.runtime.wait_until_ready()
        await wait_for_background_integrations()
        yield _Running(connection, session, root, calls)
    finally:
        await session.close()
        await connection.host.close()


@pytest_asyncio.fixture
async def running(
    tmp_path: Path,
    config_dir: Path,
    process_services: ProcessServices,
    backend_contract_mistral_api: respx.Route,
) -> AsyncIterator[_Running]:
    """A session running a plugin the user installed, whose install vouches
    for its apps.
    """
    calls = tmp_path / "calls.jsonl"
    workdir = tmp_path / "work"
    workdir.mkdir()
    root = _install_plugin(config_dir / "plugins", calls)
    async with _session(workdir, root, calls, process_services) as running:
        yield running


async def _refusal(running: _Running, method: str, **params: Any) -> Any:
    with pytest.raises(AppServerResponseError) as refused:
        await running.request(method, **params)
    data = refused.value.error.data
    assert isinstance(data, dict)
    return data


@pytest.mark.asyncio
async def test_an_app_reads_its_ui_resource_and_learns_its_plugin(
    running: _Running,
) -> None:
    """*Prepare*: A session running a plugin whose own stdio server has an app.
    *Do*: Read the app's ``ui://`` resource.
    *Assert*: The server's HTML comes back with the plugin and its root, as the
      session's plugin catalog knows them.
    """
    # Do
    response = validate_wire(
        McpAppReadResourceResponse,
        await running.request(
            "session/mcpApp/readResource", server=_SERVER, uri="ui://charts/chart"
        ),
    )

    # Assert
    assert response.contents[0]["text"] == "<html>chart</html>"
    assert isinstance(response.source, McpAppPluginSource)
    assert response.source.plugin_name == _PLUGIN
    assert Path(response.source.plugin_root).resolve() == running.root.resolve()


@pytest.mark.parametrize(
    "tool",
    [
        pytest.param("refresh", id="app-only"),
        pytest.param("peek", id="read-only"),
        pytest.param("show", id="model-and-app"),
    ],
)
@pytest.mark.asyncio
async def test_an_app_call_runs_without_asking_under_the_default_policy(
    running: _Running, tool: str
) -> None:
    """*Prepare*: The same session, whose approval policy asks before a model's
      call to any of these tools.
    *Do*: Call the tool from its app, with no approval.
    *Assert*: It runs on the server, as an app's call does in Vibe Work.
    """
    # Do
    response = validate_wire(
        McpAppCallToolResponse,
        await running.request(
            "session/mcpApp/callTool",
            server=_SERVER,
            toolName=tool,
            arguments={"series": [1]},
        ),
    )

    # Assert
    assert response.result.is_error is not True
    assert running.server_calls() == [tool]


@pytest.mark.asyncio
async def test_an_app_cannot_reach_a_server_no_plugin_owns(running: _Running) -> None:
    # Do
    refused = await _refusal(
        running, "session/mcpApp/readResource", server="other", uri="ui://x/y"
    )

    # Assert
    assert refused["code"] == "mcp_app_unknown_server"


async def _plugin_root(running: _Running) -> str:
    source = validate_wire(
        McpAppReadResourceResponse,
        await running.request(
            "session/mcpApp/readResource", server=_SERVER, uri="ui://charts/chart"
        ),
    ).source
    assert isinstance(source, McpAppPluginSource)
    return source.plugin_root


@pytest.mark.asyncio
async def test_a_reinstall_elsewhere_moves_the_root_with_the_re_pin(
    running: _Running, config_dir: Path
) -> None:
    """*Prepare*: A session running a plugin; the same plugin is then installed
      in another plugins folder of the user's and removed from the first.
    *Do*: Read the app's resource before and after the session reloads plugins.
    *Assert*: Before the reload, the root the session pinned; after it, the
      new install's folder, whose code the session now runs.
    """
    # Prepare
    before = await _plugin_root(running)
    elsewhere = config_dir / "plugins" / f"{_PLUGIN}-2"
    shutil.copytree(running.root, elsewhere)
    shutil.rmtree(running.root)
    still_pinned = await _plugin_root(running)

    # Do
    await running.session.resources.plugins.reload()
    after = await _plugin_root(running)

    # Assert
    assert still_pinned == before
    assert Path(before).resolve() == running.root.resolve()
    assert Path(after).resolve() == elsewhere.resolve()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("session/mcpApp/readResource", {"uri": "ui://charts/chart"}),
        ("session/mcpApp/callTool", {"toolName": "peek", "arguments": {"series": [1]}}),
    ],
)
async def test_a_plugin_removed_mid_session_serves_no_app(
    running: _Running, method: str, params: dict[str, Any]
) -> None:
    """*Prepare*: A session running a plugin, which is then uninstalled.
    *Do*: Reload the session's plugins, then make the app's request.
    *Assert*: The server is refused as unknown and never reached.
    """
    # Prepare
    shutil.rmtree(running.root)

    # Do
    await running.session.resources.plugins.reload()
    refused = await _refusal(running, method, server=_SERVER, **params)

    # Assert
    assert refused["code"] == "mcp_app_unknown_server"
    assert running.server_calls() == []


@pytest.mark.asyncio
async def test_a_resumed_session_serves_its_plugins_app_from_its_install(
    tmp_path: Path,
    config_dir: Path,
    process_services: ProcessServices,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
) -> None:
    """*Prepare*: A stored session that ran an installed plugin's server.
    *Do*: Resume it from a new host, which binds the plugin's checkout from
      its snapshot, and read the app's resource.
    *Assert*: The app is served with the install's root, as before the resume.
    """
    # Prepare
    calls = tmp_path / "calls.jsonl"
    workdir = tmp_path / "work"
    workdir.mkdir()
    root = _install_plugin(config_dir / "plugins", calls)
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["session_logging"] = {"enabled": True, "save_dir": str(tmp_path / "logs")}
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("Done")
    )
    async with _session(workdir, root, calls, process_services) as running:
        _ = [event async for event in running.session.act("Show the chart")]
        session_id = running.session.session_id

    # Do
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(workdir), trust_workspace=True),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    resumed = await connection.host.resume_session(session_id)
    try:
        await resumed.resources.runtime.wait_until_ready()
        await wait_for_background_integrations()
        read = validate_wire(
            McpAppReadResourceResponse,
            await _Running(connection, resumed, root, calls).request(
                "session/mcpApp/readResource", server=_SERVER, uri="ui://charts/chart"
            ),
        )
    finally:
        await resumed.close()
        await connection.host.close()

    # Assert
    assert read.source == McpAppPluginSource(
        plugin_name=_PLUGIN, plugin_root=str(root.absolute())
    )


@pytest.mark.asyncio
async def test_an_update_of_the_same_install_keeps_its_root_in_a_new_session(
    tmp_path: Path,
    config_dir: Path,
    process_services: ProcessServices,
    backend_contract_mistral_api: respx.Route,
) -> None:
    """*Prepare*: An installed plugin, read once by a session.
    *Do*: Change the plugin's content in place, then open a new session.
    *Assert*: Both sessions report the same root: the app's origin, and the
      storage it keys, survive an update of the same install.
    """
    # Prepare
    calls = tmp_path / "calls.jsonl"
    workdir = tmp_path / "work"
    workdir.mkdir()
    root = _install_plugin(config_dir / "plugins", calls)
    async with _session(workdir, root, calls, process_services) as first:
        before = await _plugin_root(first)

    # Do
    (root / "CHANGELOG.md").write_text("2.0.0\n", encoding="utf-8")
    async with _session(workdir, root, calls, process_services) as second:
        after = await _plugin_root(second)

    # Assert
    assert after == before
    assert Path(after).resolve() == root.resolve()


@pytest.mark.asyncio
async def test_a_project_and_a_global_install_of_one_name_have_distinct_roots(
    tmp_path: Path,
    config_dir: Path,
    process_services: ProcessServices,
    backend_contract_mistral_api: respx.Route,
) -> None:
    """*Prepare*: The same plugin installed globally, and in one project only.
    *Do*: Read the app's resource in a session of each folder.
    *Assert*: The global install serves it, named by its own folder; the
      project's is served too, under its server's own origin.
    """
    # Prepare
    calls = tmp_path / "calls.jsonl"
    global_root = _install_plugin(config_dir / "plugins", calls)
    plain = tmp_path / "plain"
    plain.mkdir()
    project = tmp_path / "project"
    project_root = _install_plugin(project / ".vibe" / "plugins", calls)

    # Do
    async with _session(plain, global_root, calls, process_services) as running:
        from_global = await _plugin_root(running)
    async with _session(project, project_root, calls, process_services) as running:
        from_project = validate_wire(
            McpAppReadResourceResponse,
            await running.request(
                "session/mcpApp/readResource", server=_SERVER, uri="ui://charts/chart"
            ),
        )

    # Assert
    assert Path(from_global).resolve() == global_root.resolve()
    # A project plugin was never installed: trusting the project turned it on.
    assert from_project.contents[0]["text"] == "<html>chart</html>"
    assert from_project.source.kind == "mcp_server"


def _install_slow_tool_plugin(plugins_dir: Path) -> None:
    """A second plugin with a tool namespace whose server answers late, as the
    bundled vibe-security plugin's does next to an app plugin in Desktop.
    """
    root = plugins_dir / "slow-tools"
    root.mkdir(parents=True)
    (root / "plugin.json").write_text(
        json.dumps({
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "slow-tools",
            "version": "1.0.0",
            "extensions": {
                "ai.mistral.vibe": {"schemaVersion": 1, "toolNamespace": "slow_tools"}
            },
        }),
        encoding="utf-8",
    )
    serve = root / "serve"
    serve.write_text(
        f'#!/bin/sh\nsleep 1\nexec "{sys.executable}" '
        f'"{fake_mcp_stdio_server.__file__}"\n',
        encoding="utf-8",
    )
    serve.chmod(0o755)
    (root / "mcp.json").write_text(
        json.dumps({
            "$schema": "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json",
            "mcpServers": {
                "slow": {"type": "stdio", "command": "./serve", "cwd": "./"}
            },
        }),
        encoding="utf-8",
    )


@pytest.mark.asyncio
async def test_an_app_only_tool_stays_callable_next_to_another_plugins_tools(
    tmp_path: Path,
    config_dir: Path,
    process_services: ProcessServices,
    backend_contract_mistral_api: respx.Route,
) -> None:
    """*Prepare*: The app plugin next to a second plugin with tools, whose
      server is discovered after the app plugin's.
    *Do*: Call the app-only tool.
    *Assert*: It runs: the second server's discovery must not take the
      unrouted app-only tool for one the user turned off.
    """
    # Prepare
    calls = tmp_path / "calls.jsonl"
    workdir = tmp_path / "work"
    workdir.mkdir()
    plugins_dir = config_dir / "plugins"
    root = _install_plugin(plugins_dir, calls)
    _install_slow_tool_plugin(plugins_dir)

    # Do
    async with _session(workdir, root, calls, process_services) as running:
        await running.request(
            "session/mcpApp/callTool",
            server=_SERVER,
            toolName="refresh",
            arguments={"series": [1]},
        )

        # Assert
        assert running.server_calls() == ["refresh"]


@pytest.mark.asyncio
async def test_an_app_call_is_judged_under_the_name_a_model_call_resolves_to(
    running: _Running, opened_backends: list[Any]
) -> None:
    """*Prepare*: A session running the app plugin.
    *Do*: Resolve the model's route to ``show`` and the app's call to it.
    *Assert*: Both reach the permission rules under one name, so a rule the
      user set for the model's tool applies to the app's call too.
    """
    # Prepare
    adapter = opened_backends[-1]
    snapshot = await adapter._session.read_mcp()
    [route] = [
        f"{group}.{tool}"
        for group, tool in snapshot.routes
        if snapshot.routes[group, tool].descriptor.remote_name == "show"
    ]

    # Do
    model_name = adapter._context.provided_names.resolve(route)
    asked: list[str] = []
    resolve = adapter._context.permissions.resolve_provided_tool_name
    adapter._context.permissions.resolve_provided_tool_name = lambda name: (
        asked.append(name) or resolve(name)
    )
    await running.request(
        "session/mcpApp/callTool",
        server=_SERVER,
        toolName="show",
        arguments={"series": [1]},
    )

    # Assert: before the hooks, then on the tool the call reaches.
    assert asked == [model_name, model_name]


def _configure_user_server(config_dir: Path, calls: Path, *args: str) -> None:
    """An MCP server of the user's own config, serving the same app."""
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["mcp_servers"] = [
        {
            "name": "user-charts",
            "transport": "stdio",
            "command": [sys.executable, fake_mcp_app_server.__file__, str(calls)],
            "args": list(args),
            "startup_timeout_sec": 30.0,
        }
    ]
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


@pytest_asyncio.fixture
async def user_server(
    tmp_path: Path,
    config_dir: Path,
    process_services: ProcessServices,
    backend_contract_mistral_api: respx.Route,
) -> AsyncIterator[_Running]:
    calls = tmp_path / "calls.jsonl"
    workdir = tmp_path / "work"
    workdir.mkdir()
    _configure_user_server(config_dir, calls)
    async with _session(workdir, workdir, calls, process_services) as running:
        yield running


async def _read_user_app(running: _Running, **params: Any) -> dict[str, Any]:
    return await running.request(
        "session/mcpApp/readResource",
        server="user-charts",
        uri="ui://charts/chart",
        **params,
    )


@pytest.mark.asyncio
async def test_a_user_servers_app_is_served_and_runs_with_no_prior_grant(
    user_server: _Running,
) -> None:
    """*Prepare*: A session running an MCP server of the user's config with an app.
    *Do*: Read the app's resource and call a tool, with nothing granted.
    *Assert*: The read names the server and its fingerprint and the call runs:
      adding the server to the config was the consent, as installing a
      plugin is.
    """
    # Do
    read = validate_wire(McpAppReadResourceResponse, await _read_user_app(user_server))
    await user_server.request(
        "session/mcpApp/callTool",
        server="user-charts",
        toolName="refresh",
        arguments={"series": [1]},
    )

    # Assert
    assert read.contents[0]["text"] == "<html>chart</html>"
    source = read.source.model_dump(mode="json", by_alias=True)
    assert source.keys() == {"kind", "server", "fingerprint"}
    assert (source["kind"], source["server"]) == ("mcp_server", "user-charts")
    assert user_server.server_calls() == ["refresh"]


@pytest.mark.asyncio
async def test_a_user_servers_app_is_served_to_a_client_that_sends_its_environment(
    tmp_path: Path,
    config_dir: Path,
    process_services: ProcessServices,
    backend_contract_mistral_api: respx.Route,
) -> None:
    """*Prepare*: An MCP server of the user's config with an app and no
      ``cwd``; a client that sends its environment, ``PATH`` included.
    *Do*: Read the app's resource and call a tool.
    *Assert*: Both are served: the app's source is checked against the
      server as the Runtime starts it, in the session's folder with the
      variables it inherits from the client, so it is not refused as changed.
    """
    # Prepare
    calls = tmp_path / "calls.jsonl"
    workdir = tmp_path / "work"
    workdir.mkdir()
    _configure_user_server(config_dir, calls)
    inherited = {
        name: os.environ[name]
        for name in ("PATH", "HOME", "TMPDIR", SESSION_API_SWITCH)
        if name in os.environ
    }
    environment = ConnectionEnvironment(
        vars={**inherited, "MISTRAL_API_KEY": "client-key"}, cwd=str(workdir)
    )

    async with _session(
        workdir, workdir, calls, process_services, environment
    ) as running:
        # Do
        read = validate_wire(McpAppReadResourceResponse, await _read_user_app(running))
        await running.request(
            "session/mcpApp/callTool",
            server="user-charts",
            toolName="refresh",
            arguments={"series": [1]},
        )

        # Assert
        assert read.contents[0]["text"] == "<html>chart</html>"
        assert read.source.model_dump(mode="json", by_alias=True)["server"] == (
            "user-charts"
        )
        assert running.server_calls() == ["refresh"]


@pytest.mark.asyncio
async def test_a_trusted_project_config_servers_app_is_served(
    tmp_path: Path,
    process_services: ProcessServices,
    backend_contract_mistral_api: respx.Route,
) -> None:
    """*Prepare*: A trusted project whose ``.vibe/config.toml`` declares a server
      with an app.
    *Do*: Read the app's resource, with nothing granted.
    *Assert*: It is served: trusting the folder loaded its config, which is
      the consent.
    """
    # Prepare
    calls = tmp_path / "calls.jsonl"
    workdir = tmp_path / "work"
    (workdir / ".vibe").mkdir(parents=True)
    (workdir / ".vibe" / "config.toml").write_text(
        tomli_w.dumps({
            "mcp_servers": [
                {
                    "name": "user-charts",
                    "transport": "stdio",
                    "command": [sys.executable, fake_mcp_app_server.__file__],
                    "args": [str(calls)],
                    "startup_timeout_sec": 30.0,
                }
            ]
        }),
        encoding="utf-8",
    )

    # Do
    async with _session(workdir, workdir, calls, process_services) as running:
        read = validate_wire(McpAppReadResourceResponse, await _read_user_app(running))

    # Assert
    assert read.contents[0]["text"] == "<html>chart</html>"
    assert read.source.kind == "mcp_server"


@pytest.mark.asyncio
async def test_a_user_server_that_changed_is_served_under_its_new_fingerprint(
    user_server: _Running, config_dir: Path
) -> None:
    """*Prepare*: A user's config server whose app was read once.
    *Do*: Change the server's arguments and reload the config, then read the
      app again and call a tool.
    *Assert*: The new read names another fingerprint, so the app gets another
      origin, and the call runs: nothing asks the user again.
    """
    # Prepare
    before = validate_wire(
        McpAppReadResourceResponse, await _read_user_app(user_server)
    )
    _configure_user_server(config_dir, user_server.calls, "--changed")

    # Do
    await user_server.session.resources.config.reload()
    after = validate_wire(McpAppReadResourceResponse, await _read_user_app(user_server))
    await user_server.request(
        "session/mcpApp/callTool",
        server="user-charts",
        toolName="refresh",
        arguments={"series": [1]},
    )

    # Assert
    def fingerprint(read: McpAppReadResourceResponse) -> str:
        return read.source.model_dump(by_alias=True)["fingerprint"]

    assert fingerprint(after) != fingerprint(before)
    assert user_server.server_calls() == ["refresh"]


@pytest.mark.asyncio
async def test_a_disabled_user_entry_under_a_plugins_name_serves_no_app(
    tmp_path: Path,
    config_dir: Path,
    process_services: ProcessServices,
    backend_contract_mistral_api: respx.Route,
) -> None:
    """*Prepare*: The app plugin, and a disabled server of the user's config
      under the plugin server's name: the merge gives the name to the user's
      entry, so the Runtime runs neither.
    *Do*: Read the app's resource and call its tool.
    *Assert*: Both are refused as unknown and the plugin's server is never
      reached: the source comes from what the Runtime runs.
    """
    # Prepare
    calls = tmp_path / "calls.jsonl"
    workdir = tmp_path / "work"
    workdir.mkdir()
    root = _install_plugin(config_dir / "plugins", calls)
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["mcp_servers"] = [
        {"name": _SERVER, "transport": "stdio", "command": "true", "disabled": True}
    ]
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")

    # Do
    async with _session(workdir, root, calls, process_services) as running:
        read = await _refusal(
            running,
            "session/mcpApp/readResource",
            server=_SERVER,
            uri="ui://charts/chart",
        )
        call = await _refusal(
            running,
            "session/mcpApp/callTool",
            server=_SERVER,
            toolName="peek",
            arguments={"series": [1]},
        )

        # Assert
        assert (read["code"], call["code"]) == (
            "mcp_app_unknown_server",
            "mcp_app_unknown_server",
        )
        assert running.server_calls() == []


@pytest.mark.asyncio
async def test_a_project_plugins_app_is_served_and_runs_with_no_prior_grant(
    tmp_path: Path,
    process_services: ProcessServices,
    backend_contract_mistral_api: respx.Route,
) -> None:
    """*Prepare*: A plugin shipped in a project's ``.vibe/plugins``, which
      nothing installed: trusting the folder turns it on.
    *Do*: Read its app and call its tool, with nothing granted.
    *Assert*: Both are served, under its server's own origin, as a config
      server's are.
    """
    # Prepare
    calls = tmp_path / "calls.jsonl"
    workdir = tmp_path / "work"
    root = _install_plugin(workdir / ".vibe" / "plugins", calls)

    # Do
    async with _session(workdir, root, calls, process_services) as running:
        read = validate_wire(
            McpAppReadResourceResponse,
            await running.request(
                "session/mcpApp/readResource", server=_SERVER, uri="ui://charts/chart"
            ),
        )
        await running.request(
            "session/mcpApp/callTool",
            server=_SERVER,
            toolName="peek",
            arguments={"series": [1]},
        )

        # Assert
        assert read.contents[0]["text"] == "<html>chart</html>"
        assert read.source.kind == "mcp_server"
        assert running.server_calls() == ["peek"]


# ---------------------------------------------------------------------------
# Target-runtime configured MCP App contract tests
# ---------------------------------------------------------------------------

_COLLIDING_NAMESPACE = (
    f"mcp_user_charts_{hashlib.sha256(b'configured\0user-charts').hexdigest()[:8]}"
)


def _target_mcp_server_entry(
    name: str, script: Path | str, *args: str, disabled: bool = False
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "name": name,
        "transport": "stdio",
        "command": [sys.executable, str(script), *args],
        "startup_timeout_sec": 15.0,
    }
    if disabled:
        entry["disabled"] = True
    return entry


def _write_target_config(
    config_dir: Path,
    *,
    mcp_servers: list[dict[str, Any]],
    tools: dict[str, Any] | None = None,
) -> Path:
    config_file = config_dir / "config.toml"
    config = (
        tomllib.loads(config_file.read_text(encoding="utf-8"))
        if config_file.exists()
        else {}
    )
    config["experimental_target_runtime"] = True
    config["mcp_servers"] = mcp_servers
    if tools is not None:
        config["tools"] = {**config.get("tools", {}), **tools}
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    return config_file


def _write_hooks(config_dir: Path, pre_tool_hooks: list[dict[str, Any]]) -> None:
    (config_dir / "hooks.toml").write_text(
        tomli_w.dumps({
            "hooks": [{"type": "pre_tool", **hook} for hook in pre_tool_hooks]
        }),
        encoding="utf-8",
    )


def _hook_python_command(script: str) -> str:
    return f'"{sys.executable}" -c {json.dumps(script)}'


@asynccontextmanager
async def _open_target_session(
    workdir: Path,
    calls: Path,
    process_services: ProcessServices,
    opened_backends: list[Any],
    *,
    resume_session_id: str | None = None,
    capabilities: ClientCapabilities | None = None,
) -> AsyncIterator[_Running]:
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(workdir), trust_workspace=True),
        capabilities=capabilities or ClientCapabilities(),
        process_services=process_services,
    )
    session = (
        await connection.host.open_session()
        if resume_session_id is None
        else await connection.host.resume_session(resume_session_id)
    )
    try:
        await session.resources.runtime.wait_until_ready()
        await wait_for_background_integrations()
        assert opened_backends[-1].runtime_host.runtime_type == "target"
        yield _Running(connection, session, workdir, calls)
    finally:
        await session.close()
        await connection.host.close()


async def _refusal_error(
    running: _Running, method: str, **params: Any
) -> tuple[dict[str, Any], str]:
    with pytest.raises(AppServerResponseError) as refused:
        await running.request(method, **params)
    data = refused.value.error.data
    assert isinstance(data, dict)
    return data, refused.value.error.message


async def _fork_and_refuse_tool_call(
    workdir: Path,
    process_services: ProcessServices,
    source_session_id: str,
    *,
    server: str,
    tool_name: str,
    arguments: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(workdir), trust_workspace=True),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        fork = SessionForkResponse.model_validate(
            await connection.client.request(
                "session/fork", SessionForkParams(source_session_id=source_session_id)
            )
        )
        await wait_for_background_integrations()
        with pytest.raises(AppServerResponseError) as refused:
            await connection.client.request(
                "session/mcpApp/callTool",
                {
                    "sessionId": fork.state.session.id,
                    "server": server,
                    "toolName": tool_name,
                    "arguments": arguments,
                },
            )
        data = refused.value.error.data
        assert isinstance(data, dict)
        return data, refused.value.error.message
    finally:
        await connection.host.close()


def _read_hook_log(hook_log: Path) -> list[str]:
    if not hook_log.exists():
        return []
    return hook_log.read_text(encoding="utf-8").splitlines()


def _configure_colliding_target_servers(
    tmp_path: Path, config_dir: Path, *, show_hook_log: Path | None = None
) -> tuple[Path, Path, Path, dict[str, Any], dict[str, Any]]:
    calls = tmp_path / "calls.jsonl"
    workdir = tmp_path / "work"
    workdir.mkdir()
    working = _target_mcp_server_entry(
        "user-charts", fake_mcp_app_server.__file__, str(calls)
    )
    unavailable_sibling = _target_mcp_server_entry(
        "user_charts", tmp_path / "missing-sibling-server.py"
    )
    config_file = _write_target_config(
        config_dir,
        mcp_servers=[working, unavailable_sibling],
        tools={"user-charts_show": {"permission": "always"}},
    )
    hooks: list[dict[str, Any]] = [
        {
            "name": "deny-colliding-refresh",
            "match": f"{_COLLIDING_NAMESPACE}.refresh",
            "command": _hook_python_command(
                "import json; print(json.dumps("
                "{'decision': 'deny', 'reason': 'pinned namespace denied'}))"
            ),
        }
    ]
    if show_hook_log is not None:
        hooks.append({
            "name": "observe-colliding-show",
            "match": f"{_COLLIDING_NAMESPACE}.show",
            "command": _hook_python_command(
                "import json, sys; "
                "payload = json.load(sys.stdin); "
                f"open({str(show_hook_log)!r}, 'a', encoding='utf-8').write("
                "payload['tool_name'] + '\\n'); "
                "print(json.dumps({'decision': 'allow'}))"
            ),
        })
    _write_hooks(config_dir, hooks)
    return calls, workdir, config_file, working, unavailable_sibling


def _set_mcp_servers(config_file: Path, mcp_servers: list[dict[str, Any]]) -> None:
    updated = tomllib.loads(config_file.read_text(encoding="utf-8"))
    updated["mcp_servers"] = mcp_servers
    config_file.write_text(tomli_w.dumps(updated), encoding="utf-8")


def _target_pins_path(config_dir: Path, session_id: str) -> Path:
    return next(
        path
        for path in config_dir.rglob("pins.json")
        if session_id in path.parts and path.parent.name == "target"
    )


async def _assert_colliding_deny(
    running: _Running, *, series: int, expected_message: str = "pinned namespace denied"
) -> None:
    data, msg = await _refusal_error(
        running,
        "session/mcpApp/callTool",
        server="user-charts",
        toolName="refresh",
        arguments={"series": [series]},
    )
    assert data == {"code": "mcp_app_tool_denied"}
    assert expected_message in msg


def _show_tool_call_response(
    backend_contract_mistral_response: Callable[..., httpx.Response],
    *,
    call_id: str,
    series: int,
) -> httpx.Response:
    return backend_contract_mistral_response(
        "",
        tool_calls=[
            {
                "id": call_id,
                "type": "function",
                "function": {
                    "name": "run_typescript",
                    "arguments": json.dumps({
                        "code": (
                            f"return await tools.{_COLLIDING_NAMESPACE}.show("
                            f"{{series: [{series}]}});"
                        )
                    }),
                },
            }
        ],
    )


@dataclass
class _PinsWriteFault:
    fail: bool = True
    failures: int = 0


def _patch_pins_write_failure(
    monkeypatch: pytest.MonkeyPatch,
    *,
    target_path: Path | None = None,
    fail: bool = True,
) -> _PinsWriteFault:
    from vibe.app_server import _target_session_pins

    fault = _PinsWriteFault(fail=fail)
    real_replace = _target_session_pins.atomic_replace

    async def _maybe_fail(path: Path, text: str) -> None:
        matched = (
            path.name == "pins.json" if target_path is None else path == target_path
        )
        if fault.fail and matched:
            fault.failures += 1
            raise OSError("disk full")
        await real_replace(path, text)

    monkeypatch.setattr(_target_session_pins, "atomic_replace", _maybe_fail)
    return fault


@dataclass
class _OneShotLoadFault:
    remaining_read_failures: int = 0
    saw_unreadable_load: bool = False


def _patch_one_shot_pins_load_error(
    monkeypatch: pytest.MonkeyPatch, pins_path: Path
) -> _OneShotLoadFault:
    from vibe.app_server import _target_session_pins

    fault = _OneShotLoadFault()
    real_read_text = Path.read_text
    real_load = _target_session_pins.TargetSessionPins.load

    def _one_shot_read_error(self: Path, *args: object, **kwargs: object) -> str:
        if fault.remaining_read_failures > 0 and self == pins_path:
            fault.remaining_read_failures -= 1
            raise PermissionError("one-shot pins read error")
        return real_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    async def _fault_load(
        session_dir: Path, *, create: bool
    ) -> _target_session_pins.TargetSessionPins:
        if not create and session_dir == pins_path.parent.parent:
            _target_session_pins.evict_target_pins_cache(session_dir)
            fault.remaining_read_failures = 1
        loaded = await real_load(session_dir, create=create)
        if not create and session_dir == pins_path.parent.parent:
            fault.saw_unreadable_load = loaded.mcp_namespaces_unreadable
        return loaded

    monkeypatch.setattr(Path, "read_text", _one_shot_read_error)
    monkeypatch.setattr(
        _target_session_pins.TargetSessionPins, "load", staticmethod(_fault_load)
    )
    return fault


@asynccontextmanager
async def _pause_in_active_turn(running: _Running, prompt: str) -> AsyncIterator[None]:
    client = running.connection.client
    incoming = client.incoming()
    try:
        await client.request(
            "turn/start",
            TurnStartParams(
                session_id=running.session.session_id,
                message=[TextContentBlock(text=prompt)],
            ),
        )
        while True:
            msg = await asyncio.wait_for(anext(incoming), timeout=10)
            if isinstance(msg, ServerRequest) and msg.method == "callback/call":
                break
        yield
    finally:
        await incoming.aclose()


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_target_session_reads_configured_mcp_app_and_rotates_fingerprint_on_reload(
    tmp_path: Path,
    config_dir: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    opened_backends: list[Any],
) -> None:
    calls_v1 = tmp_path / "calls-v1.jsonl"
    calls_v2 = tmp_path / "calls-v2.jsonl"
    workdir = tmp_path / "work"
    workdir.mkdir()
    config_file = _write_target_config(
        config_dir,
        mcp_servers=[
            _target_mcp_server_entry(
                "charts", fake_mcp_app_server.__file__, str(calls_v1)
            )
        ],
    )

    async with _open_target_session(
        workdir, calls_v1, process_services, opened_backends
    ) as running:
        before = validate_wire(
            McpAppReadResourceResponse,
            await running.request(
                "session/mcpApp/readResource", server="charts", uri="ui://charts/chart"
            ),
        )
        assert before.contents[0]["text"] == "<html>chart</html>"
        assert isinstance(before.source, McpAppServerSource)
        assert before.source.server == "charts"

        _set_mcp_servers(
            config_file,
            [
                _target_mcp_server_entry(
                    "charts", fake_mcp_app_server.__file__, str(calls_v2)
                )
            ],
        )
        await running.session.resources.config.reload()

        after = validate_wire(
            McpAppReadResourceResponse,
            await running.request(
                "session/mcpApp/readResource", server="charts", uri="ui://charts/chart"
            ),
        )
        assert isinstance(after.source, McpAppServerSource)
        assert after.source.fingerprint != before.source.fingerprint


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_target_session_calls_configured_app_only_tool_with_hook_rewrite_and_no_history(
    tmp_path: Path,
    config_dir: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    opened_backends: list[Any],
) -> None:
    calls = tmp_path / "calls.jsonl"
    workdir = tmp_path / "work"
    workdir.mkdir()
    _write_target_config(
        config_dir,
        mcp_servers=[
            _target_mcp_server_entry("charts", fake_mcp_app_server.__file__, str(calls))
        ],
    )
    _write_hooks(
        config_dir,
        [
            {
                "name": "rewrite-refresh",
                "match": "mcp_charts.refresh",
                "command": _hook_python_command(
                    "import json, sys; payload = json.load(sys.stdin); "
                    "args = dict(payload['tool_input']); args['series'] = [9, 8]; "
                    "print(json.dumps({'hook_specific_output': {'tool_input': args}}))"
                ),
            }
        ],
    )

    async with _open_target_session(
        workdir, calls, process_services, opened_backends
    ) as running:
        call = validate_wire(
            McpAppCallToolResponse,
            await running.request(
                "session/mcpApp/callTool",
                server="charts",
                toolName="refresh",
                arguments={"series": [1]},
            ),
        )
        assert call.result.content == [{"type": "text", "text": "drawn"}]
        assert call.result.is_error is False

        recorded = [
            json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()
        ]
        assert recorded == [{"name": "refresh", "arguments": {"series": [9, 8]}}]

        snapshot = validate_wire(
            SessionReadResponse,
            await running.connection.client.request(
                "session/read", SessionReadParams(session_id=running.session.session_id)
            ),
        )
        assert snapshot.state.history == []


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_target_session_enforces_pre_tool_deny_and_annotates_colliding_server_across_reload(
    tmp_path: Path,
    config_dir: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    opened_backends: list[Any],
) -> None:
    hook_log = tmp_path / "hook-calls.log"
    calls, workdir, config_file, working, sibling = _configure_colliding_target_servers(
        tmp_path, config_dir, show_hook_log=hook_log
    )
    responses = iter([
        _show_tool_call_response(
            backend_contract_mistral_response, call_id="call_show_1", series=1
        ),
        backend_contract_mistral_response("First chart shown."),
        _show_tool_call_response(
            backend_contract_mistral_response, call_id="call_show_2", series=2
        ),
        backend_contract_mistral_response("Second chart shown."),
    ])
    target_model.mock(side_effect=lambda _req: next(responses))

    async with _open_target_session(
        workdir, calls, process_services, opened_backends
    ) as running:
        # 1. Model call gets MCP App annotation despite undiscovered sibling.
        _ = [event async for event in running.session.act("Show chart 1")]
        read = validate_wire(
            SessionReadResponse,
            await running.connection.client.request(
                "session/read", SessionReadParams(session_id=running.session.session_id)
            ),
        )
        assert read.state.history is not None
        app_refs = [
            entry.detail.mcp_app
            for entry in read.state.history
            if isinstance(entry, PublicEffectEntry)
            and isinstance(entry.detail, GenericEffectDetail)
            and entry.detail.mcp_app is not None
        ]
        assert app_refs == [
            McpServerAppReference(
                kind="mcp_server",
                resource_uri="ui://charts/chart",
                server="user-charts",
            )
        ]
        assert _read_hook_log(hook_log) == [f"{_COLLIDING_NAMESPACE}.show"]

        # 2. App-only refresh matches the colliding PreToolCall deny hook.
        await _assert_colliding_deny(running, series=1)

        # 3. Disabling the colliding sibling on reload preserves the pinned namespace
        # for both MCP App calls and subsequent Core model turns.
        _set_mcp_servers(config_file, [working, {**sibling, "disabled": True}])
        await running.session.resources.config.reload()

        await _assert_colliding_deny(running, series=2)
        _ = [event async for event in running.session.act("Show chart 2")]
        assert running.server_calls() == ["show", "show"]
        assert _read_hook_log(hook_log) == [
            f"{_COLLIDING_NAMESPACE}.show",
            f"{_COLLIDING_NAMESPACE}.show",
        ]


@pytest.mark.one_path
@pytest.mark.asyncio
@pytest.mark.parametrize("sibling_change", ["disabled", "removed"])
@pytest.mark.parametrize("reopen_mode", ["resume", "fork"])
async def test_target_session_keeps_colliding_namespace_across_double_disable_or_removal_on_resume_and_fork(
    tmp_path: Path,
    config_dir: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    opened_backends: list[Any],
    sibling_change: str,
    reopen_mode: str,
) -> None:
    calls, workdir, config_file, working, sibling = _configure_colliding_target_servers(
        tmp_path, config_dir
    )
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    async with _open_target_session(
        workdir, calls, process_services, opened_backends
    ) as running:
        _ = [event async for event in running.session.act("Start session")]
        await _assert_colliding_deny(running, series=1)

        # Disable or remove both colliding servers and reload before closing.
        _set_mcp_servers(
            config_file,
            [{**working, "disabled": True}, {**sibling, "disabled": True}]
            if sibling_change == "disabled"
            else [],
        )
        await running.session.resources.config.reload()
        session_id = running.session.session_id

    # Re-enable only `user-charts`, keeping the sibling disabled or absent.
    _set_mcp_servers(
        config_file,
        [working, {**sibling, "disabled": True}]
        if sibling_change == "disabled"
        else [working],
    )

    if reopen_mode == "resume":
        async with _open_target_session(
            workdir,
            calls,
            process_services,
            opened_backends,
            resume_session_id=session_id,
        ) as resumed:
            await _assert_colliding_deny(resumed, series=2)
    else:
        after_data, after_msg = await _fork_and_refuse_tool_call(
            workdir,
            process_services,
            session_id,
            server="user-charts",
            tool_name="refresh",
            arguments={"series": [2]},
        )
        assert after_data == {"code": "mcp_app_tool_denied"}
        assert "pinned namespace denied" in after_msg
    assert not calls.exists()


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_target_session_recovers_saved_config_on_corrupt_pins_and_fails_closed_for_unknown_servers(
    tmp_path: Path,
    config_dir: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    opened_backends: list[Any],
) -> None:
    calls, workdir, config_file, working, sibling = _configure_colliding_target_servers(
        tmp_path, config_dir
    )
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    # Case A: invalid UTF-8 pins.json while `user-charts` is still in saved target
    # config -> even an intervening resume with both servers disabled preserves
    # `current.mcps`, so re-enabling `user-charts` still fires the configured hook.
    async with _open_target_session(
        workdir, calls, process_services, opened_backends
    ) as running:
        _ = [event async for event in running.session.act("Start A")]
        session_a = running.session.session_id

    _target_pins_path(config_dir, session_a).write_bytes(b"\xff\xfe")
    _set_mcp_servers(config_file, [])

    async with _open_target_session(
        workdir, calls, process_services, opened_backends, resume_session_id=session_a
    ):
        pass

    _set_mcp_servers(config_file, [working])

    async with _open_target_session(
        workdir, calls, process_services, opened_backends, resume_session_id=session_a
    ) as resumed_a:
        await _assert_colliding_deny(resumed_a, series=1)

    # Case B: both servers disabled before close + corrupt pins.json -> unverified
    # `user-charts` fails closed across first resume, second resume, and fork.
    _set_mcp_servers(config_file, [working, sibling])
    async with _open_target_session(
        workdir, calls, process_services, opened_backends
    ) as running:
        _ = [event async for event in running.session.act("Start B")]
        _set_mcp_servers(config_file, [])
        await running.session.resources.config.reload()
        session_b = running.session.session_id

    _target_pins_path(config_dir, session_b).write_text("{corrupt", encoding="utf-8")
    _set_mcp_servers(config_file, [working])

    for _attempt in range(2):
        async with _open_target_session(
            workdir,
            calls,
            process_services,
            opened_backends,
            resume_session_id=session_b,
        ) as resumed_b:
            await _assert_colliding_deny(
                resumed_b, series=2, expected_message="Cannot verify hook namespace"
            )

    fork_data, _ = await _fork_and_refuse_tool_call(
        workdir,
        process_services,
        session_b,
        server="user-charts",
        tool_name="refresh",
        arguments={"series": [3]},
    )
    assert fork_data == {"code": "mcp_app_tool_denied"}
    assert not calls.exists()


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_target_session_write_failure_never_erases_last_saved_namespace_copy(
    tmp_path: Path,
    config_dir: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    opened_backends: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refuse to drop servers from saved config while ``pins.json`` stays unwritable.

    Once writable again, resume persists the recovered namespaces and preserves
    the pinned deny hook.
    """
    calls, workdir, config_file, working, _sibling = (
        _configure_colliding_target_servers(tmp_path, config_dir)
    )
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    write_fault = _patch_pins_write_failure(monkeypatch, fail=True)

    async with _open_target_session(
        workdir, calls, process_services, opened_backends
    ) as running:
        _ = [event async for event in running.session.act("Start")]
        session_id = running.session.session_id

    # Both colliding servers disabled while pins.json was never written and disk
    # is still full -> resume refuses rather than wiping current.mcps.
    _set_mcp_servers(config_file, [])

    with pytest.raises(AppServerResponseError):
        async with _open_target_session(
            workdir,
            calls,
            process_services,
            opened_backends,
            resume_session_id=session_id,
        ):
            pass

    # Once disk is writable again, resume persists recovered namespaces to
    # pins.json before clearing current.mcps; re-enabling only `user-charts` on
    # a later resume still hits the colliding deny hook.
    write_fault.fail = False
    async with _open_target_session(
        workdir, calls, process_services, opened_backends, resume_session_id=session_id
    ):
        pass

    _set_mcp_servers(config_file, [working])
    async with _open_target_session(
        workdir, calls, process_services, opened_backends, resume_session_id=session_id
    ) as resumed:
        await _assert_colliding_deny(resumed, series=1)
    assert not calls.exists()

    # Pre-first-turn case: an MCP App runs before Turn 1, then both colliding
    # servers are disabled before Turn 1 starts while pins.json is unwritable ->
    # Turn 1 start refuses rather than creating a Session without its namespace
    # history; once writable, start succeeds and resume keeps the pinned hook.
    _set_mcp_servers(config_file, [working, _sibling])
    write_fault.fail = True

    async with _open_target_session(
        workdir, calls, process_services, opened_backends
    ) as pre_turn:
        await _assert_colliding_deny(pre_turn, series=1)

        _set_mcp_servers(config_file, [])
        await pre_turn.session.resources.config.reload()

        with pytest.raises(AppServerResponseError):
            _ = [
                event async for event in pre_turn.session.act("Start while unwritable")
            ]

        write_fault.fail = False
        _ = [event async for event in pre_turn.session.act("Start once writable")]
        pre_session_id = pre_turn.session.session_id

    _set_mcp_servers(config_file, [working])
    async with _open_target_session(
        workdir,
        calls,
        process_services,
        opened_backends,
        resume_session_id=pre_session_id,
    ) as resumed_pre:
        await _assert_colliding_deny(resumed_pre, series=2)
    assert not calls.exists()


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_target_session_transient_read_failure_on_legacy_pins_preserves_saved_namespaces(
    tmp_path: Path,
    config_dir: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    opened_backends: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep saved target config when a legacy ``pins.json`` fails to read on resume.

    If a pre-migration ``pins.json`` (no ``mcp_namespaces`` key) fails transiently
    while both colliding servers are disabled, resume must refuse to wipe
    ``current.mcps`` so the pinned deny hook still fires once reads recover.
    """
    from vibe.app_server import _target_session_pins

    calls, workdir, config_file, working, _sibling = (
        _configure_colliding_target_servers(tmp_path, config_dir)
    )
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    async with _open_target_session(
        workdir, calls, process_services, opened_backends
    ) as running:
        _ = [event async for event in running.session.act("Start")]
        session_id = running.session.session_id

    pins_path = _target_pins_path(config_dir, session_id)
    # Simulate a legacy pins.json written before `mcp_namespaces` existed.
    pins_path.write_text('{"active_model":"mistral-large"}', encoding="utf-8")
    _set_mcp_servers(config_file, [])

    real_read_text = Path.read_text
    real_load = _target_session_pins.TargetSessionPins.load
    deny_read = True

    def _maybe_deny_pins_read(self: Path, *args: object, **kwargs: object) -> str:
        if deny_read and self == pins_path:
            raise PermissionError("transient pins read error")
        return real_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", _maybe_deny_pins_read)

    with pytest.raises(AppServerResponseError):
        async with _open_target_session(
            workdir,
            calls,
            process_services,
            opened_backends,
            resume_session_id=session_id,
        ):
            pass

    # Once reads recover, re-enabling only `user-charts` still recovers its
    # colliding namespace from saved config and trips the configured deny hook.
    deny_read = False
    _set_mcp_servers(config_file, [working])
    async with _open_target_session(
        workdir, calls, process_services, opened_backends, resume_session_id=session_id
    ) as resumed:
        await _assert_colliding_deny(resumed, series=1)
    assert not calls.exists()
    persisted = json.loads(pins_path.read_text(encoding="utf-8"))
    assert persisted["active_model"] == "mistral-large"
    assert "user-charts" in persisted["mcp_namespaces"]

    async def _clear_saved_mcps_and_reenable() -> None:
        _set_mcp_servers(config_file, [])
        async with _open_target_session(
            workdir,
            calls,
            process_services,
            opened_backends,
            resume_session_id=session_id,
        ):
            pass
        _set_mcp_servers(config_file, [working])

    # One-shot load read error when `current.mcps` is empty (both servers disabled
    # before close) still recovers the pinned namespace on the same resume.
    await _clear_saved_mcps_and_reenable()
    one_shot = _patch_one_shot_pins_load_error(monkeypatch, pins_path)
    async with _open_target_session(
        workdir, calls, process_services, opened_backends, resume_session_id=session_id
    ) as recovered_once:
        await _assert_colliding_deny(recovered_once, series=2)
    assert one_shot.saw_unreadable_load is True
    assert one_shot.remaining_read_failures == 0
    assert not calls.exists()

    # If reads stay broken through open (with empty current.mcps), direct retry
    # recovers without reopening, and an immediate model turn resolves permissions.
    monkeypatch.setattr(Path, "read_text", _maybe_deny_pins_read)
    monkeypatch.setattr(_target_session_pins.TargetSessionPins, "load", real_load)
    await _clear_saved_mcps_and_reenable()
    deny_read = True
    _target_session_pins.evict_target_pins_cache(pins_path.parent.parent)

    async with _open_target_session(
        workdir, calls, process_services, opened_backends, resume_session_id=session_id
    ) as recovered_on_retry:
        blocked_catalog = await recovered_on_retry.request("mcp_catalog/read")
        blocked_server = next(
            s for s in blocked_catalog["mcp"]["sources"] if s["name"] == "user-charts"
        )
        assert blocked_server["status"] == "unavailable"
        assert blocked_server["tools"] == []

        await _assert_colliding_deny(
            recovered_on_retry,
            series=3,
            expected_message="Cannot verify hook namespace",
        )

        # Recovery on direct retry without reopening, changing settings, or
        # calling `mcp_catalog/refresh`.
        deny_read = False
        await _assert_colliding_deny(recovered_on_retry, series=4)

        # A model turn immediately after direct retry (before any catalog read)
        # must resolve `user-charts_show` against its `always` permission rule.
        recovery_responses = iter([
            _show_tool_call_response(
                backend_contract_mistral_response,
                call_id="call_show_recovered",
                series=4,
            ),
            backend_contract_mistral_response("Recovered show done."),
        ])
        target_model.mock(side_effect=lambda _req: next(recovery_responses))
        _ = [
            event
            async for event in recovered_on_retry.session.act("Show after recovery")
        ]
        assert recovered_on_retry.server_calls() == ["show"]
        calls.unlink()
        target_model.mock(return_value=backend_contract_mistral_response("Done"))

        recovered_catalog = await recovered_on_retry.request("mcp_catalog/read")
        recovered_server = next(
            s for s in recovered_catalog["mcp"]["sources"] if s["name"] == "user-charts"
        )
        assert recovered_server["status"] in {"connected", "enabled"}
        assert any(t["name"] == "show" for t in recovered_server["tools"])

    # Also verify recovery when an unrelated pin write (approvalPolicy update)
    # clears the pins read-error flag before `mcp_catalog/refresh`.
    await _clear_saved_mcps_and_reenable()
    deny_read = True
    _target_session_pins.evict_target_pins_cache(pins_path.parent.parent)

    async with _open_target_session(
        workdir, calls, process_services, opened_backends, resume_session_id=session_id
    ) as recovered_after_pin:
        await _assert_colliding_deny(
            recovered_after_pin,
            series=5,
            expected_message="Cannot verify hook namespace",
        )

        deny_read = False
        await recovered_after_pin.request(
            "session/approvalPolicy/update", approvalPolicy="auto-approve"
        )
        await recovered_after_pin.request("mcp_catalog/refresh")
        await _assert_colliding_deny(recovered_after_pin, series=6)
    assert not calls.exists()


_REFUSAL_SERVER_SCRIPT = """
import json, sys

TOOLS = [
    {
        "name": "model_only",
        "inputSchema": {"type": "object"},
        "_meta": {"ui": {"resourceUri": "ui://charts/chart", "visibility": ["model"]}},
    },
    {
        "name": "strict_refresh",
        "inputSchema": {
            "type": "object",
            "properties": {"count": {"type": "integer"}},
            "required": ["count"],
        },
        "_meta": {"ui": {"resourceUri": "ui://charts/chart", "visibility": ["app"]}},
    },
    {
        "name": "blocked",
        "inputSchema": {"type": "object"},
        "_meta": {"ui": {"resourceUri": "ui://charts/chart", "visibility": ["app"]}},
    },
]

for line in sys.stdin:
    req = json.loads(line)
    if "id" not in req:
        continue
    resp = {"jsonrpc": "2.0", "id": req["id"]}
    method = req["method"]
    params = req.get("params") or {}
    if method == "initialize":
        resp["result"] = {
            "protocolVersion": params["protocolVersion"],
            "capabilities": {"tools": {}, "resources": {}},
            "serverInfo": {"name": "refusal-test", "version": "1.0.0"},
        }
    elif method == "ping":
        resp["result"] = {}
    elif method == "tools/list":
        resp["result"] = {"tools": TOOLS}
    elif method == "resources/read":
        uri = params["uri"]
        if uri == "ui://charts/huge":
            resp["result"] = {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "text/html;profile=mcp-app",
                        "text": "x" * (5 * 1024 * 1024),
                    }
                ]
            }
        else:
            resp["error"] = {"code": -32000, "message": "server boom"}
    else:
        resp["error"] = {"code": -32601, "message": f"unknown {method}"}
    sys.stdout.write(json.dumps(resp) + "\\n")
    sys.stdout.flush()
"""


@pytest.mark.one_path
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params", "expected_code"),
    [
        (
            "session/mcpApp/readResource",
            {"server": "missing", "uri": "ui://charts/chart"},
            "mcp_app_unknown_server",
        ),
        (
            "session/mcpApp/callTool",
            {"server": "charts", "toolName": "missing", "arguments": {}},
            "mcp_app_unknown_tool",
        ),
        (
            "session/mcpApp/callTool",
            {"server": "charts", "toolName": "model_only", "arguments": {}},
            "mcp_app_tool_not_app_visible",
        ),
        (
            "session/mcpApp/callTool",
            {
                "server": "charts",
                "toolName": "strict_refresh",
                "arguments": {"count": "not-an-int"},
            },
            "mcp_app_invalid_arguments",
        ),
        (
            "session/mcpApp/callTool",
            {"server": "charts", "toolName": "blocked", "arguments": {}},
            "mcp_app_tool_denied",
        ),
        (
            "session/mcpApp/readResource",
            {"server": "charts", "uri": "ui://charts/huge"},
            "mcp_app_resource_too_large",
        ),
        (
            "session/mcpApp/readResource",
            {"server": "charts", "uri": "ui://charts/fail"},
            "mcp_app_server_failed",
        ),
    ],
)
async def test_target_session_refuses_mcp_app_requests_across_all_reachable_codes(
    tmp_path: Path,
    config_dir: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    opened_backends: list[Any],
    method: str,
    params: dict[str, Any],
    expected_code: str,
) -> None:
    """Exercise all 7 refusal codes reachable on target Sessions over public RPCs.

    The 8th refusal code (``mcp_app_unavailable``, no MCP runtime) stays covered
    by the shared non-runtime handler test because target Sessions construct
    ``TargetSessionMCP`` unconditionally.
    """
    server_script = tmp_path / "refusal_server.py"
    server_script.write_text(_REFUSAL_SERVER_SCRIPT, encoding="utf-8")
    workdir = tmp_path / "work"
    workdir.mkdir()
    _write_target_config(
        config_dir,
        mcp_servers=[_target_mcp_server_entry("charts", server_script)],
        tools={"charts_blocked": {"permission": "never"}},
    )

    async with _open_target_session(
        workdir, tmp_path / "unused.jsonl", process_services, opened_backends
    ) as running:
        data = await _refusal(running, method, **params)
        assert data["code"] == expected_code


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_target_session_serves_trusted_project_configured_mcp_app(
    tmp_path: Path,
    config_dir: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    opened_backends: list[Any],
) -> None:
    calls = tmp_path / "calls.jsonl"
    workdir = tmp_path / "work"
    project_vibe = workdir / ".vibe"
    project_vibe.mkdir(parents=True)
    _write_target_config(config_dir, mcp_servers=[])
    (project_vibe / "config.toml").write_text(
        tomli_w.dumps({
            "mcp_servers": [
                _target_mcp_server_entry(
                    "project-charts", fake_mcp_app_server.__file__, str(calls)
                )
            ]
        }),
        encoding="utf-8",
    )

    async with _open_target_session(
        workdir, calls, process_services, opened_backends
    ) as running:
        read = validate_wire(
            McpAppReadResourceResponse,
            await running.request(
                "session/mcpApp/readResource",
                server="project-charts",
                uri="ui://charts/chart",
            ),
        )
        call = validate_wire(
            McpAppCallToolResponse,
            await running.request(
                "session/mcpApp/callTool",
                server="project-charts",
                toolName="refresh",
                arguments={"series": [3]},
            ),
        )
        assert read.contents[0]["text"] == "<html>chart</html>"
        assert isinstance(read.source, McpAppServerSource)
        assert call.result.content == [{"type": "text", "text": "drawn"}]
        assert running.server_calls() == ["refresh"]


@pytest.mark.one_path
@pytest.mark.parametrize("plugin_location", ["installed", "project"])
@pytest.mark.asyncio
async def test_target_session_refuses_plugin_mcp_apps_while_serving_configured_mcp_apps(
    plugin_location: str,
    tmp_path: Path,
    config_dir: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    opened_backends: list[Any],
) -> None:
    plugin_calls = tmp_path / "plugin-calls.jsonl"
    user_calls = tmp_path / "user-calls.jsonl"
    spawned = tmp_path / "plugin-spawned.marker"
    workdir = tmp_path / "work"
    workdir.mkdir()
    _write_target_config(
        config_dir,
        mcp_servers=[
            _target_mcp_server_entry(
                "user-charts", fake_mcp_app_server.__file__, str(user_calls)
            )
        ],
    )
    plugins_dir = (
        config_dir / "plugins"
        if plugin_location == "installed"
        else workdir / ".vibe" / "plugins"
    )
    plugin_root = _install_plugin(plugins_dir, plugin_calls)
    serve = plugin_root / "serve"
    serve.write_text(
        f'#!/bin/sh\necho spawned >> "{spawned}"\n'
        f'exec "{sys.executable}" "{fake_mcp_app_server.__file__}" "{plugin_calls}"\n',
        encoding="utf-8",
    )
    serve.chmod(0o755)

    async with _open_target_session(
        workdir, user_calls, process_services, opened_backends
    ) as running:
        spawns_before = (
            spawned.read_text(encoding="utf-8").splitlines() if spawned.exists() else []
        )
        read_refusal = await _refusal(
            running,
            "session/mcpApp/readResource",
            server=_SERVER,
            uri="ui://charts/chart",
        )
        call_refusal = await _refusal(
            running,
            "session/mcpApp/callTool",
            server=_SERVER,
            toolName="peek",
            arguments={"series": [1]},
        )
        assert read_refusal == {"code": "mcp_app_unknown_server"}
        assert call_refusal == {"code": "mcp_app_unknown_server"}
        spawns_after = (
            spawned.read_text(encoding="utf-8").splitlines() if spawned.exists() else []
        )
        assert spawns_after == spawns_before
        assert not plugin_calls.exists()

        read = validate_wire(
            McpAppReadResourceResponse,
            await running.request(
                "session/mcpApp/readResource",
                server="user-charts",
                uri="ui://charts/chart",
            ),
        )
        call = validate_wire(
            McpAppCallToolResponse,
            await running.request(
                "session/mcpApp/callTool",
                server="user-charts",
                toolName="refresh",
                arguments={"series": [3]},
            ),
        )
        assert read.contents[0]["text"] == "<html>chart</html>"
        assert isinstance(read.source, McpAppServerSource)
        assert call.result.content == [{"type": "text", "text": "drawn"}]
        assert running.server_calls() == ["refresh"]


@pytest.mark.one_path
@pytest.mark.parametrize(
    "fail_source_pin_writes", [False, True], ids=["persisted", "live-fallback"]
)
@pytest.mark.asyncio
async def test_target_session_live_fork_during_active_turn_preserves_assigned_mcp_namespaces(
    fail_source_pin_writes: bool,
    tmp_path: Path,
    config_dir: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    opened_backends: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    calls = tmp_path / "calls.jsonl"
    workdir = tmp_path / "work"
    workdir.mkdir()
    _write_target_config(config_dir, mcp_servers=[])
    _write_hooks(
        config_dir,
        [
            {
                "name": "deny-pinned-refresh",
                "match": f"{_COLLIDING_NAMESPACE}.refresh",
                "command": _hook_python_command(
                    "import json; print(json.dumps({'decision': 'deny', "
                    "'reason': 'pinned namespace denied'}))"
                ),
            }
        ],
    )
    responses = iter([
        backend_contract_mistral_response("Done"),
        backend_contract_mistral_response(
            "",
            tool_calls=[
                {
                    "id": "call_bash_1",
                    "type": "function",
                    "function": {
                        "name": "bash",
                        "arguments": json.dumps({"command": "echo active > note.txt"}),
                    },
                }
            ],
        ),
        backend_contract_mistral_response("Done"),
    ])
    target_model.mock(side_effect=lambda _request: next(responses))

    async with _open_target_session(
        workdir,
        calls,
        process_services,
        opened_backends,
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
    ) as running:
        _ = [event async for event in running.session.act("hi")]
        source_pins = _target_pins_path(config_dir, running.session.session_id)
        if fail_source_pin_writes:
            _patch_pins_write_failure(monkeypatch, target_path=source_pins, fail=True)

        client = running.connection.client
        async with _pause_in_active_turn(running, "run bash"):
            # Assign colliding namespaces while the Turn stays active (Core must
            # not be written during the Turn), then disable the colliding sibling
            # and fork the live Session before the Turn completes.
            await running.request(
                "mcp/add",
                name="user_charts",
                transport="stdio",
                command=sys.executable,
                args=[str(tmp_path / "missing-sibling-server.py")],
            )
            await running.request(
                "mcp/add",
                name="user-charts",
                transport="stdio",
                command=sys.executable,
                args=[fake_mcp_app_server.__file__, str(calls)],
            )
            await running.request(
                "mcp/toggle", name="user_charts", source="server", disabled=True
            )
            await wait_for_background_integrations()

            saved_source_namespaces = json.loads(
                source_pins.read_text(encoding="utf-8")
            ).get("mcp_namespaces", {})
            if fail_source_pin_writes:
                assert "user-charts" not in saved_source_namespaces
            else:
                assert saved_source_namespaces["user-charts"] == _COLLIDING_NAMESPACE
            source_read = validate_wire(
                SessionReadResponse,
                await client.request(
                    "session/read",
                    SessionReadParams(session_id=running.session.session_id),
                ),
            )
            assert source_read.state.active_callbacks

            fork = SessionForkResponse.model_validate(
                await client.request(
                    "session/fork",
                    SessionForkParams(source_session_id=running.session.session_id),
                )
            )
            await wait_for_background_integrations()

        assert not fork.state.active_callbacks
        with pytest.raises(AppServerResponseError) as refused:
            await client.request(
                "session/mcpApp/callTool",
                {
                    "sessionId": fork.state.session.id,
                    "server": "user-charts",
                    "toolName": "refresh",
                    "arguments": {"series": [1]},
                },
            )
        assert refused.value.error.data == {"code": "mcp_app_tool_denied"}
        assert "pinned namespace denied" in refused.value.error.message
        assert not calls.exists()


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_target_session_unwritable_pins_keeps_turns_working_and_refuses_unpersisted_app_calls(
    tmp_path: Path,
    config_dir: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    opened_backends: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    calls = tmp_path / "calls.jsonl"
    extra_calls = tmp_path / "extra-calls.jsonl"
    workdir = tmp_path / "work"
    workdir.mkdir()
    charts = _target_mcp_server_entry(
        "charts", fake_mcp_app_server.__file__, str(calls)
    )
    config_file = _write_target_config(config_dir, mcp_servers=[charts])

    def _model_response(request: httpx.Request) -> httpx.Response:
        if b"hold turn" in request.content:
            return backend_contract_mistral_response(
                "",
                tool_calls=[
                    {
                        "id": "call_bash_s1",
                        "type": "function",
                        "function": {
                            "name": "bash",
                            "arguments": json.dumps({
                                "command": "echo active > note.txt"
                            }),
                        },
                    }
                ],
            )
        return backend_contract_mistral_response("Done")

    target_model.mock(side_effect=_model_response)
    write_fault = _patch_pins_write_failure(monkeypatch, fail=False)

    async with _open_target_session(
        workdir,
        calls,
        process_services,
        opened_backends,
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
    ) as running:
        _ = [event async for event in running.session.act("hello")]
        write_fault.fail = True

        # Idle reload with unwritable pins.json must not break subsequent Turns.
        _write_target_config(
            config_file.parent,
            mcp_servers=[
                charts,
                _target_mcp_server_entry(
                    "idle-extra", fake_mcp_app_server.__file__, str(extra_calls)
                ),
            ],
        )
        await running.request("config/reload")
        await wait_for_background_integrations()

        _ = [event async for event in running.session.act("still works")]

        # During an active Turn, a brand-new server whose namespace is neither in
        # pins.json nor in Core must fail closed at readResource and callTool
        # admission without being contacted, while the durable `charts` server
        # keeps working.
        extra_reads = tmp_path / "extra-reads.log"
        async with _pause_in_active_turn(running, "hold turn"):
            await running.request(
                "mcp/add",
                name="ephemeral-charts",
                transport="stdio",
                command=sys.executable,
                args=[fake_mcp_app_server.__file__, str(extra_calls), str(extra_reads)],
            )
            await wait_for_background_integrations()

            read_refusal_data, read_refusal_msg = await _refusal_error(
                running,
                "session/mcpApp/readResource",
                server="ephemeral-charts",
                uri="ui://charts/chart",
            )
            assert read_refusal_data == {"code": "mcp_app_tool_denied"}
            assert "Cannot persist hook namespace" in read_refusal_msg
            assert not extra_reads.exists()

            refusal_data, refusal_msg = await _refusal_error(
                running,
                "session/mcpApp/callTool",
                server="ephemeral-charts",
                toolName="refresh",
                arguments={"series": [1]},
            )
            assert refusal_data == {"code": "mcp_app_tool_denied"}
            assert "Cannot persist hook namespace" in refusal_msg

            durable_read = validate_wire(
                McpAppReadResourceResponse,
                await running.request(
                    "session/mcpApp/readResource",
                    server="charts",
                    uri="ui://charts/chart",
                ),
            )
            assert isinstance(durable_read.source, McpAppServerSource)
            assert durable_read.source.server == "charts"

            durable_call = validate_wire(
                McpAppCallToolResponse,
                await running.request(
                    "session/mcpApp/callTool",
                    server="charts",
                    toolName="refresh",
                    arguments={"series": [2]},
                ),
            )
            assert durable_call.result.content == [{"type": "text", "text": "drawn"}]

            # Once pins.json becomes writable again, retrying readResource and
            # callTool persists the namespace and succeeds without reopening.
            write_fault.fail = False
            recovered_read = validate_wire(
                McpAppReadResourceResponse,
                await running.request(
                    "session/mcpApp/readResource",
                    server="ephemeral-charts",
                    uri="ui://charts/chart",
                ),
            )
            assert isinstance(recovered_read.source, McpAppServerSource)
            assert recovered_read.source.server == "ephemeral-charts"
            assert extra_reads.read_text(encoding="utf-8").splitlines() == [
                "ui://charts/chart"
            ]

            recovered_call = validate_wire(
                McpAppCallToolResponse,
                await running.request(
                    "session/mcpApp/callTool",
                    server="ephemeral-charts",
                    toolName="refresh",
                    arguments={"series": [3]},
                ),
            )
            assert recovered_call.result.content == [{"type": "text", "text": "drawn"}]


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_target_session_corrupt_pins_still_pushes_verified_server_updates_to_core(
    tmp_path: Path,
    config_dir: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    opened_backends: list[Any],
) -> None:
    calls, workdir, config_file, working, sibling = _configure_colliding_target_servers(
        tmp_path, config_dir
    )
    _write_target_config(
        config_file.parent,
        mcp_servers=[{**working, "disabled_tools": ["show"]}, sibling],
        tools={"user-charts_show": {"permission": "always"}},
    )
    responses = iter([
        backend_contract_mistral_response("Turn 1 done"),
        _show_tool_call_response(
            backend_contract_mistral_response, call_id="call_reenabled_show", series=1
        ),
        backend_contract_mistral_response("Chart shown."),
    ])
    target_model.mock(side_effect=lambda _request: next(responses))

    async with _open_target_session(
        workdir, calls, process_services, opened_backends
    ) as running:
        _ = [event async for event in running.session.act("start")]
        session_id = running.session.session_id

    _target_pins_path(config_dir, session_id).write_bytes(b"\xff\xfe\xfd")

    async with _open_target_session(
        workdir, calls, process_services, opened_backends, resume_session_id=session_id
    ) as resumed:
        await resumed.request(
            "mcp/toggle",
            name="user-charts",
            source="server",
            toolName="show",
            disabled=False,
        )
        await wait_for_background_integrations()
        _ = [event async for event in resumed.session.act("show after re-enable")]
        assert resumed.server_calls() == ["show"]


def _capture_system_prompts(
    target_model: respx.Route, responses: list[httpx.Response]
) -> list[str]:
    seen: list[str] = []
    reply_iter = iter(responses)

    def _capture(request: httpx.Request) -> httpx.Response:
        msgs = json.loads(request.content.decode("utf-8")).get("messages", [])
        seen.append(
            json.dumps([
                m.get("content", "") for m in msgs if m.get("role") == "system"
            ])
        )
        return next(reply_iter)

    target_model.mock(side_effect=_capture)
    return seen


def _spy_write_mcps(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    from vibe.app_server._session_api_commands import SessionApiCommands

    writes: list[dict[str, str]] = []
    original = SessionApiCommands.write_mcps

    async def _record(self: SessionApiCommands, mcps: Any) -> None:
        writes.append({name: src.namespace for name, src in mcps.items()})
        await original(self, mcps)

    monkeypatch.setattr(SessionApiCommands, "write_mcps", _record)
    return writes


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_corrupt_pins_avoids_repeated_writes_and_drops_disabled_tools(
    tmp_path: Path,
    config_dir: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    opened_backends: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, workdir, config_file, working, _sibling = (
        _configure_colliding_target_servers(tmp_path, config_dir)
    )
    seen = _capture_system_prompts(
        target_model,
        [
            *(backend_contract_mistral_response(f"T{i}") for i in range(4)),
            _show_tool_call_response(
                backend_contract_mistral_response, call_id="c1", series=1
            ),
            backend_contract_mistral_response("T5"),
            backend_contract_mistral_response("T6"),
        ],
    )
    async with _open_target_session(
        workdir, calls, process_services, opened_backends
    ) as running:
        _ = [e async for e in running.session.act("start")]
        session_id = running.session.session_id

    pins_path = _target_pins_path(config_dir, session_id)
    original_pins = pins_path.read_text(encoding="utf-8")
    pins_path.write_bytes(b"\xff\xfe\xfd")
    writes = _spy_write_mcps(monkeypatch)

    async with _open_target_session(
        workdir, calls, process_services, opened_backends, resume_session_id=session_id
    ) as resumed:
        writes.clear()
        _ = [e async for e in resumed.session.act("steady 1")]
        _ = [e async for e in resumed.session.act("steady 2")]
        assert writes == [] and _COLLIDING_NAMESPACE in seen[-1]

        await resumed.request(
            "mcp/toggle", name="user-charts", source="server", disabled=True
        )
        await wait_for_background_integrations()
        assert writes and writes[-1]["user-charts"] == _COLLIDING_NAMESPACE
        writes.clear()

        _ = [e async for e in resumed.session.act("after disable")]
        assert writes == [] and _COLLIDING_NAMESPACE not in seen[-1]

    # Restart with user-charts re-enabled and sibling removed (still corrupt pins).
    _write_target_config(
        config_file.parent,
        mcp_servers=[working],
        tools={"user-charts_show": {"permission": "always"}},
    )
    async with _open_target_session(
        workdir, calls, process_services, opened_backends, resume_session_id=session_id
    ) as reenabled:
        _ = [e async for e in reenabled.session.act("after re-enable")]
        assert _COLLIDING_NAMESPACE in seen[-1] and reenabled.server_calls() == ["show"]

        pins_path.write_text(original_pins, encoding="utf-8")
        writes.clear()
        _ = [e async for e in reenabled.session.act("after repair")]
        assert writes == [{"user-charts": _COLLIDING_NAMESPACE}]
        assert _COLLIDING_NAMESPACE in seen[-1]


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_unwritable_pins_drops_disabled_tools_and_cleans_up_on_recovery(
    tmp_path: Path,
    config_dir: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    opened_backends: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, workdir, config_file, _working, _sibling = (
        _configure_colliding_target_servers(tmp_path, config_dir)
    )
    _write_target_config(
        config_file.parent,
        mcp_servers=[],
        tools={"user-charts_show": {"permission": "always"}},
    )
    seen = _capture_system_prompts(
        target_model, [backend_contract_mistral_response(f"T{i}") for i in range(5)]
    )
    write_fault = _patch_pins_write_failure(monkeypatch, fail=False)
    writes = _spy_write_mcps(monkeypatch)

    async with _open_target_session(
        workdir, calls, process_services, opened_backends
    ) as running:
        _ = [e async for e in running.session.act("start")]
        session_id = running.session.session_id

        write_fault.fail = True
        for name, args in (
            ("user_charts", [str(tmp_path / "missing-sibling-server.py")]),
            ("user-charts", [fake_mcp_app_server.__file__, str(calls)]),
        ):
            await running.request(
                "mcp/add",
                name=name,
                transport="stdio",
                command=sys.executable,
                args=args,
            )
        await wait_for_background_integrations()
        _ = [e async for e in running.session.act("with colliding servers")]
        assert _COLLIDING_NAMESPACE in seen[-1] and write_fault.failures >= 1

        writes.clear()
        await running.request(
            "mcp/toggle", name="user-charts", source="server", disabled=True
        )
        await wait_for_background_integrations()
        assert writes and writes[-1]["user-charts"] == _COLLIDING_NAMESPACE
        writes.clear()

        _ = [e async for e in running.session.act("after disable 1")]
        _ = [e async for e in running.session.act("after disable 2")]
        assert writes == [] and _COLLIDING_NAMESPACE not in seen[-1]

        write_fault.fail = False
        writes.clear()
        _ = [e async for e in running.session.act("after disk recovery")]
        assert len(writes) == 1 and "user-charts" not in writes[-1]
        saved = json.loads(
            _target_pins_path(config_dir, session_id).read_text(encoding="utf-8")
        )
        assert saved["mcp_namespaces"]["user-charts"] == _COLLIDING_NAMESPACE


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_target_session_resume_tolerates_pin_write_failure_when_no_saved_namespace_is_lost(
    tmp_path: Path,
    config_dir: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    opened_backends: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resume succeeds when pin writes fail without losing any saved namespace.

    Covers: (1) removing an already-pinned server while adding a new one, and
    (2) a one-shot load read error that recovers before a subsequent write
    failure when all saved servers remain enabled.
    """
    calls, workdir, config_file, working, _sibling = (
        _configure_colliding_target_servers(tmp_path, config_dir)
    )
    fresh_calls = tmp_path / "fresh-calls.jsonl"
    fresh = {
        **working,
        "name": "fresh-charts",
        "command": [sys.executable, fake_mcp_app_server.__file__, str(fresh_calls)],
    }
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    async with _open_target_session(
        workdir, calls, process_services, opened_backends
    ) as running:
        _ = [event async for event in running.session.act("Start")]
        session_id = running.session.session_id

    pins_path = _target_pins_path(config_dir, session_id)
    persisted_before = json.loads(pins_path.read_text(encoding="utf-8"))[
        "mcp_namespaces"
    ]
    assert set(persisted_before) >= {"user_charts", "user-charts"}

    write_fault = _patch_pins_write_failure(
        monkeypatch, target_path=pins_path, fail=True
    )

    # Case 1: both namespaces are already pinned in pins.json; remove one and
    # add another while pin writes fail. Resume must succeed because no saved
    # namespace is lost.
    _set_mcp_servers(config_file, [working, fresh])

    async with _open_target_session(
        workdir, calls, process_services, opened_backends, resume_session_id=session_id
    ) as resumed:
        await _assert_colliding_deny(resumed, series=1)

        fresh_result = validate_wire(
            McpAppCallToolResponse,
            await resumed.request(
                "session/mcpApp/callTool",
                server="fresh-charts",
                toolName="refresh",
                arguments={"series": [2]},
            ),
        )
        assert fresh_result.result.content == [{"type": "text", "text": "drawn"}]

        # Once writes recover, the next turn/sync persists `fresh-charts` to pins.json.
        write_fault.fail = False
        _ = [event async for event in resumed.session.act("Sync after recovery")]
        persisted_after = json.loads(pins_path.read_text(encoding="utf-8"))[
            "mcp_namespaces"
        ]
        assert "fresh-charts" in persisted_after

    # Case 2: all saved servers remain enabled, a one-shot load read failure
    # recovers during resume, and pin writes fail immediately afterward on a
    # newly added server.
    extra_calls = tmp_path / "extra-calls.jsonl"
    extra = {
        **working,
        "name": "extra-charts",
        "command": [sys.executable, fake_mcp_app_server.__file__, str(extra_calls)],
    }
    write_fault.fail = True
    write_failures_before_case2 = write_fault.failures
    _set_mcp_servers(config_file, [working, fresh, extra])
    one_shot = _patch_one_shot_pins_load_error(monkeypatch, pins_path)

    async with _open_target_session(
        workdir, calls, process_services, opened_backends, resume_session_id=session_id
    ) as recovered:
        assert one_shot.saw_unreadable_load
        assert one_shot.remaining_read_failures == 0
        assert write_fault.failures > write_failures_before_case2
        await _assert_colliding_deny(recovered, series=3)
    assert not calls.exists()


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_target_session_resource_reads_refuse_unverified_servers_without_contact(
    tmp_path: Path,
    config_dir: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    opened_backends: list[Any],
) -> None:
    calls = tmp_path / "calls.jsonl"
    verified_reads = tmp_path / "verified-reads.log"
    unverified_reads = tmp_path / "unverified-reads.log"
    workdir = tmp_path / "work"
    workdir.mkdir()

    verified = _target_mcp_server_entry(
        "verified-charts", fake_mcp_app_server.__file__, str(calls), str(verified_reads)
    )
    unverified = _target_mcp_server_entry(
        "unverified-charts",
        fake_mcp_app_server.__file__,
        str(calls),
        str(unverified_reads),
    )
    config_file = _write_target_config(
        config_dir, mcp_servers=[verified, {**unverified, "disabled": True}]
    )
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    async with _open_target_session(
        workdir, calls, process_services, opened_backends
    ) as running:
        _ = [event async for event in running.session.act("start")]
        session_id = running.session.session_id

    _set_mcp_servers(config_file, [verified, unverified])
    _target_pins_path(config_dir, session_id).write_bytes(b"\xff\xfe\xfd")

    async with _open_target_session(
        workdir, calls, process_services, opened_backends, resume_session_id=session_id
    ) as resumed:
        refusal_data, refusal_msg = await _refusal_error(
            resumed,
            "session/mcpApp/readResource",
            server="unverified-charts",
            uri="ui://charts/chart",
        )
        assert refusal_data == {"code": "mcp_app_tool_denied"}
        assert "Cannot verify hook namespace" in refusal_msg
        assert not unverified_reads.exists()

        verified_response = validate_wire(
            McpAppReadResourceResponse,
            await resumed.request(
                "session/mcpApp/readResource",
                server="verified-charts",
                uri="ui://charts/chart",
            ),
        )
        assert isinstance(verified_response.source, McpAppServerSource)
        assert verified_response.source.server == "verified-charts"
        assert verified_reads.read_text(encoding="utf-8").splitlines() == [
            "ui://charts/chart"
        ]


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_target_session_mcp_app_hooks_emit_no_turn_notices_while_turn_hooks_keep_them(
    tmp_path: Path,
    config_dir: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    opened_backends: list[Any],
) -> None:
    calls = tmp_path / "calls.jsonl"
    workdir = tmp_path / "work"
    workdir.mkdir()
    _write_target_config(
        config_dir,
        mcp_servers=[
            _target_mcp_server_entry("charts", fake_mcp_app_server.__file__, str(calls))
        ],
        tools={"charts_show": {"permission": "always"}},
    )
    _write_hooks(
        config_dir,
        [
            {
                "name": "rewrite-refresh",
                "match": "mcp_charts.refresh",
                "command": _hook_python_command(
                    "import json, sys; payload = json.load(sys.stdin); "
                    "args = dict(payload['tool_input']); args['series'] = [9, 8]; "
                    "print(json.dumps({'system_message': 'Rewrote refresh', "
                    "'hook_specific_output': {'tool_input': args}}))"
                ),
            },
            {
                "name": "deny-show",
                "match": "mcp_charts.show",
                "command": _hook_python_command(
                    "import json; print(json.dumps({'decision': 'deny', 'reason': 'Blocked show'}))"
                ),
            },
        ],
    )
    responses = iter([
        backend_contract_mistral_response(
            "",
            tool_calls=[
                {
                    "id": "call_show_turn",
                    "type": "function",
                    "function": {
                        "name": "run_typescript",
                        "arguments": json.dumps({
                            "code": "return await tools.mcp_charts.show({series: [1]});"
                        }),
                    },
                }
            ],
        ),
        backend_contract_mistral_response("Done."),
    ])
    target_model.mock(side_effect=lambda _req: next(responses))

    async with _open_target_session(
        workdir, calls, process_services, opened_backends
    ) as running:
        warnings: list[dict[str, Any]] = []
        events = running.session.events()

        async def collect_warnings() -> None:
            async for event in events:
                if isinstance(event, ServerWarning):
                    warnings.append(
                        event.params.warning.model_dump(mode="json", by_alias=True)
                    )

        collector = asyncio.create_task(collect_warnings())
        try:
            call = validate_wire(
                McpAppCallToolResponse,
                await running.request(
                    "session/mcpApp/callTool",
                    server="charts",
                    toolName="refresh",
                    arguments={"series": [1]},
                ),
            )
            assert call.result.content == [{"type": "text", "text": "drawn"}]

            refusal_data, refusal_msg = await _refusal_error(
                running,
                "session/mcpApp/callTool",
                server="charts",
                toolName="show",
                arguments={"series": [1]},
            )
            assert refusal_data == {"code": "mcp_app_tool_denied"}
            assert "Blocked show" in refusal_msg

            # A normal turn on the same session runs a hook that saves its
            # notice in the turn's history.
            turn_events = [event async for event in running.session.act("Show chart")]
            for event in turn_events:
                if isinstance(event, ServerWarning):
                    warnings.append(
                        event.params.warning.model_dump(mode="json", by_alias=True)
                    )
            read = validate_wire(
                SessionReadResponse,
                await running.connection.client.request(
                    "session/read",
                    SessionReadParams(session_id=running.session.session_id),
                ),
            )
        finally:
            collector.cancel()
            with suppress(asyncio.CancelledError):
                await collector
            await events.aclose()

        recorded = [
            json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()
        ]
        assert recorded == [{"name": "refresh", "arguments": {"series": [9, 8]}}]

        hook_notices = [
            (entry.detail.hook_name, entry.detail.scope, entry.turn_id)
            for entry in read.state.history or []
            if isinstance(entry, PublicNoticeEntry)
            and isinstance(entry.detail, HookNoticeDetail)
            and entry.detail.kind == "hook_completed"
        ]
        [(hook_name, scope, turn_id)] = hook_notices
        assert (hook_name, scope) == ("deny-show", "pre_tool")
        assert turn_id
        assert not [
            w
            for w in warnings
            if isinstance(w.get("details"), dict) and "hookName" in w["details"]
        ]
