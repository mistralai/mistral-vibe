"""An MCP App's requests through the app server, against a real MCP server."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
import json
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
    BackendContractConnection,
    connect_backend_contract_host,
    wait_for_background_integrations,
)
from tests.stubs import fake_mcp_app_server, fake_mcp_stdio_server
from vibe.app_server._model import validate_wire
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.protocol import (
    AppServerResponseError,
    ClientCapabilities,
    McpAppCallToolResponse,
    McpAppPluginSource,
    McpAppReadResourceResponse,
    SessionOptions,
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
    workdir: Path, root: Path, calls: Path, process_services: ProcessServices
) -> AsyncIterator[_Running]:
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(workdir), trust_workspace=True),
        capabilities=ClientCapabilities(),
        process_services=process_services,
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
