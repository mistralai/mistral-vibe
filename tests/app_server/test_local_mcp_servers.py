"""The user's local MCP servers as Desktop's settings list them. No test here
starts a server: the servers' state comes from a snapshot the test makes.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
import json
from pathlib import Path
import tomllib
from typing import Any, Never

import pytest
import pytest_asyncio
import tomli_w

from mistralai_vibe_local_harness.vibe import MCPRouteSnapshot
from mistralai_vibe_local_harness.vibe._mcp_models import (
    MCP_DISCOVERY_PENDING,
    MCPSourceState,
)
from vibe.app_server._local_mcp_servers import (
    LocalMCPServerOrigin,
    project_local_mcp_servers,
    server_origin,
)
from vibe.app_server._local_mcp_tools import LocalMCPTools
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess, create_harness_server
from vibe.app_server.client import AppServerClient
from vibe.app_server.protocol import ClientInfo
from vibe.app_server.transport import memory_transport_pair
from vibe.core.config import MCPServer, MCPStdio, MCPStreamableHttp


def _snapshot(*sources: MCPSourceState) -> MCPRouteSnapshot:
    return MCPRouteSnapshot(
        catalog_revision="1",
        route_revision="1",
        groups=(),
        routes={},
        sources=sources,
        tools=(),
    )


def _stdio(name: str, **overrides: Any) -> MCPStdio:
    return MCPStdio.model_validate({
        "name": name,
        "transport": "stdio",
        "command": "uvx",
        **overrides,
    })


def _project(
    *servers: MCPServer | tuple[MCPServer, LocalMCPServerOrigin, str | None],
    snapshot: MCPRouteSnapshot | None = None,
    waited: bool = False,
    enabled_tools: Sequence[str] = (),
    disabled_tools: Sequence[str] = (),
) -> list[dict[str, Any]]:
    entries: list[tuple[MCPServer, LocalMCPServerOrigin, str | None]] = [
        server if isinstance(server, tuple) else (server, "user", None)
        for server in servers
    ]
    return [
        server.model_dump(mode="json", by_alias=True)
        for server in project_local_mcp_servers(
            entries,
            snapshot,
            waited=waited,
            enabled_tools=enabled_tools,
            disabled_tools=disabled_tools,
        )
    ]


@pytest.mark.parametrize(
    ("state", "status", "error"),
    [
        (MCPSourceState(name="docs", status="connected"), "connected", None),
        (
            MCPSourceState(name="docs", status="unavailable", error="mcp_timeout"),
            "unavailable",
            "mcp_timeout",
        ),
        (MCPSourceState(name="docs", status="needs_auth"), "needs_auth", None),
        (
            MCPSourceState(
                name="docs", status="unavailable", error=MCP_DISCOVERY_PENDING
            ),
            "starting",
            None,
        ),
    ],
)
def test_a_server_shows_the_state_it_was_last_seen_in(
    state: MCPSourceState, status: str, error: str | None
) -> None:
    [listed] = _project(_stdio("docs"), snapshot=_snapshot(state), waited=True)

    assert (listed["status"], listed["error"]) == (status, error)


@pytest.mark.parametrize(
    ("disabled", "seen", "status"),
    [
        (True, MCPSourceState(name="docs", status="connected"), "disabled"),
        (
            True,
            MCPSourceState(name="docs", status="unavailable", error="mcp_timeout"),
            "disabled",
        ),
        (False, MCPSourceState(name="docs", status="disabled"), "starting"),
    ],
)
def test_the_config_says_whether_a_server_is_turned_off(
    disabled: bool, seen: MCPSourceState, status: str
) -> None:
    # The snapshot was taken before the server was turned off, or back on.
    [listed] = _project(_stdio("docs", disabled=disabled), snapshot=_snapshot(seen))

    assert (listed["status"], listed["error"]) == (status, None)


def test_a_state_this_version_does_not_know_is_passed_on() -> None:
    state = MCPSourceState(name="docs", status="enabled")
    object.__setattr__(state, "status", "restarting")

    [listed] = _project(_stdio("docs"), snapshot=_snapshot(state))

    assert listed["status"] == "restarting"


@pytest.mark.parametrize(
    ("server", "waited", "status"),
    [
        (_stdio("docs"), False, "starting"),
        (_stdio("docs"), True, "unavailable"),
        (_stdio("docs", disabled=True), False, "disabled"),
    ],
)
def test_a_server_no_snapshot_has_seen(
    server: MCPStdio, waited: bool, status: str
) -> None:
    [listed] = _project(server, waited=waited)

    assert listed["status"] == status


def test_the_list_sends_none_of_a_servers_settings() -> None:
    local = _stdio(
        "docs",
        command=["npx", "-y", "docs-server"],
        args=["--token", "secret-arg"],
        env={"TOKEN": "secret-env"},
    )
    remote = MCPStreamableHttp.model_validate({
        "name": "remote",
        "transport": "streamable-http",
        "url": "https://example.test/mcp?key=secret-url",
        "auth": {"type": "static", "headers": {"X-Team": "secret-header"}},
    })

    listed = _project(local, remote)

    assert [sorted(server) for server in listed] == [
        ["error", "name", "origin", "pluginName", "status", "transport"]
    ] * 2
    assert [server["transport"] for server in listed] == ["stdio", "streamable-http"]
    assert "secret" not in str(listed)


def test_a_plugin_server_names_its_plugin() -> None:
    [listed] = _project((_stdio("docs"), "plugin", "acme"))

    assert (listed["origin"], listed["pluginName"]) == ("plugin", "acme")


@pytest.mark.parametrize(
    ("layer", "origin"),
    [
        ("user-toml", "user"),
        ("environment", "environment"),
        ("admin", "organization"),
        ("managed-toml", "organization"),
        ("user-fragments-toml", "other"),
        (None, "other"),
    ],
)
def test_a_server_origin_is_the_layer_declaring_it(
    layer: str | None, origin: str
) -> None:
    assert (
        server_origin(
            layer,
            writable="user-toml",
            locking=frozenset({"environment", "admin", "managed-toml"}),
        )
        == origin
    )


def _write_user_config(config_dir: Path, **settings: Any) -> None:
    path = config_dir / "config.toml"
    document = tomllib.loads(path.read_text(encoding="utf-8"))
    document.update(settings)
    path.write_text(tomli_w.dumps(document), encoding="utf-8")


def _write_managed_config(config_dir: Path, **settings: Any) -> None:
    path = config_dir.parent / "managed" / "managed_config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(tomli_w.dumps(settings), encoding="utf-8")


@pytest_asyncio.fixture
async def client(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> AsyncIterator[AppServerClient]:
    async def no_session(*args: object, **kwargs: object) -> Never:
        raise AssertionError("The local MCP settings must not open a session")

    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(process, "build_unified_session_context", no_session)
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport, transport_kind="in_process", process=process
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    try:
        await client.initialize(
            ClientInfo(name="desktop", version="1", entrypoint="desktop")
        )
        await client.notify("initialized")
        yield client
    finally:
        await client.close()
        await process.close()


@pytest.fixture
def ready_servers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every server is ready, and none starts."""

    @asynccontextmanager
    async def using(self: LocalMCPTools, config: object) -> AsyncIterator[object]:
        yield object()

    async def configure(
        self: LocalMCPTools, current: object, catalog: Any, config: object, **_: object
    ) -> tuple[MCPRouteSnapshot, bool]:
        return (
            _snapshot(
                *(
                    MCPSourceState(name=server.name, status="connected")
                    for server in catalog.servers
                )
            ),
            True,
        )

    monkeypatch.setattr(LocalMCPTools, "_using", using)
    monkeypatch.setattr(LocalMCPTools, "_configure", configure)


@pytest.fixture
def nothing_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    """A list that would start a server fails instead."""

    def using(self: LocalMCPTools, config: object) -> Never:
        raise AssertionError("This list must not start a server")

    monkeypatch.setattr(LocalMCPTools, "_using", using)


SERVER = {"name": "docs", "transport": "stdio", "command": "uvx"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("nothing_starts")
async def test_the_list_starts_nothing_until_asked_to_wait(
    client: AppServerClient, config_dir: Path
) -> None:
    _write_user_config(
        config_dir, mcp_servers=[SERVER, {**SERVER, "name": "off", "disabled": True}]
    )

    listed = await client.request("mcp_local/servers/list", {})

    assert listed["enabled"] is True
    assert [
        (server["name"], server["origin"], server["status"])
        for server in listed["servers"]
    ] == [("docs", "user", "starting"), ("off", "user", "disabled")]


@pytest.mark.asyncio
@pytest.mark.usefixtures("ready_servers")
async def test_the_waited_list_shows_each_servers_state_and_origin(
    client: AppServerClient, config_dir: Path
) -> None:
    _write_user_config(config_dir, mcp_servers=[SERVER])
    _write_managed_config(config_dir, mcp_servers=[{**SERVER, "name": "corp"}])

    listed = await client.request("mcp_local/servers/list", {"wait": True})

    assert [
        (server["name"], server["origin"], server["status"])
        for server in listed["servers"]
    ] == [("docs", "user", "connected"), ("corp", "organization", "connected")]


@pytest.mark.asyncio
async def test_a_list_without_wait_shows_the_state_the_servers_were_last_seen_in(
    client: AppServerClient, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs: list[str] = []
    seen = _snapshot(MCPSourceState(name="docs", status="needs_auth"))

    class FakeMCPRuntime:
        snapshot = _snapshot()
        discovery_due = False

        def __init__(self, **_: object) -> None:
            runs.append("opened")

        async def reconfigure(self, *_: object, **__: object) -> None:
            runs.append("configured")

        async def discover_pending(self, **_: object) -> MCPRouteSnapshot:
            runs.append("discovered")
            self.snapshot = seen
            return seen

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(
        "mistralai_vibe_local_harness.vibe._mcp_runtime.MCPRuntime", FakeMCPRuntime
    )
    _write_user_config(config_dir, mcp_servers=[SERVER])

    waited = await client.request("mcp_local/servers/list", {"wait": True})
    # Its cached tools go stale: a list without wait must not refresh them.
    FakeMCPRuntime.discovery_due = True
    listed = await client.request("mcp_local/servers/list", {})

    assert [server["status"] for server in waited["servers"]] == ["needs_auth"]
    assert [server["status"] for server in listed["servers"]] == ["needs_auth"]
    assert runs == ["opened", "configured", "discovered"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("nothing_starts")
async def test_a_server_two_layers_declare_comes_from_the_higher_one(
    client: AppServerClient, config_dir: Path
) -> None:
    _write_user_config(config_dir, mcp_servers=[SERVER])
    _write_managed_config(config_dir, mcp_servers=[SERVER])

    listed = await client.request("mcp_local/servers/list", {})

    assert [(server["name"], server["origin"]) for server in listed["servers"]] == [
        ("docs", "organization")
    ]


def _install_plugin(config_dir: Path, name: str, *servers: str) -> None:
    root = config_dir / "plugins" / name
    root.mkdir(parents=True)
    (root / "plugin.json").write_text(
        json.dumps({
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": name,
            "version": "1.0.0",
            "description": "Docs.",
        }),
        encoding="utf-8",
    )
    (root / "mcp.json").write_text(
        json.dumps({
            "$schema": "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json",
            "mcpServers": {
                server: {"type": "stdio", "command": "uvx"} for server in servers
            },
        }),
        encoding="utf-8",
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("nothing_starts")
async def test_a_plugin_server_declared_under_a_configured_name_is_not_listed(
    client: AppServerClient, config_dir: Path
) -> None:
    # Loading the plugins drops every server declared as ``docs``, a name the
    # config owns, before the two get names of their own. With those names,
    # the list's own filter couldn't hide them.
    _write_user_config(config_dir, mcp_servers=[SERVER])
    _install_plugin(config_dir, "acme", "docs", "charts")
    _install_plugin(config_dir, "beta", "docs")

    listed = await client.request("mcp_local/servers/list", {})

    assert [
        (server["name"], server["origin"], server["pluginName"])
        for server in listed["servers"]
    ] == [("docs", "user", None), ("charts", "plugin", "acme")]


@pytest.mark.asyncio
@pytest.mark.usefixtures("nothing_starts")
async def test_a_plugin_server_whose_name_the_config_took_is_not_listed(
    client: AppServerClient, config_dir: Path
) -> None:
    # Two plugins that declare ``docs`` each get a name of their own, which a
    # configured server can take.
    _install_plugin(config_dir, "acme", "docs")
    _install_plugin(config_dir, "beta", "docs")
    plugins = await client.request("mcp_local/servers/list", {})
    taken, kept = (server["name"] for server in plugins["servers"])
    _write_user_config(config_dir, mcp_servers=[{**SERVER, "name": taken}])

    listed = await client.request("mcp_local/servers/list", {})

    assert [(server["name"], server["origin"]) for server in listed["servers"]] == [
        (taken, "user"),
        (kept, "plugin"),
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("nothing_starts")
async def test_mcp_turned_off_lists_no_server(
    client: AppServerClient, config_dir: Path
) -> None:
    _write_user_config(config_dir, mcp_servers=[SERVER])
    _write_managed_config(config_dir, enable_mcp=False)

    listed = await client.request("mcp_local/servers/list", {"wait": True})

    assert listed == {"enabled": False, "servers": []}


@pytest.mark.asyncio
@pytest.mark.usefixtures("nothing_starts")
@pytest.mark.parametrize(
    ("servers", "managed"),
    [([SERVER], {"enable_mcp": False}), ([], {})],
    ids=["mcp turned off", "no server left"],
)
async def test_a_list_with_nothing_to_run_stops_the_servers_it_ran(
    client: AppServerClient,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    servers: list[dict[str, Any]],
    managed: dict[str, Any],
) -> None:
    dropped: list[str] = []

    async def drop_runtime(self: LocalMCPTools) -> None:
        dropped.append("dropped")

    monkeypatch.setattr(LocalMCPTools, "drop_runtime", drop_runtime)
    _write_user_config(config_dir, mcp_servers=servers)
    _write_managed_config(config_dir, **managed)

    await client.request("mcp_local/servers/list", {"wait": True})

    assert dropped == ["dropped"]


@pytest.mark.parametrize(
    ("enabled_tools", "disabled_tools", "waited", "seen"),
    [
        (["clientsrv_*"], [], False, None),
        (["clientsrv_*"], [], True, MCPSourceState(name="docs", status="disabled")),
        ([], ["docs_*"], True, MCPSourceState(name="docs", status="disabled")),
        (["clientsrv_*"], [], False, MCPSourceState(name="docs", status="connected")),
    ],
)
def test_a_filter_excluded_server_is_projected_as_disabled_not_starting(
    enabled_tools: list[str],
    disabled_tools: list[str],
    waited: bool,
    seen: MCPSourceState | None,
) -> None:
    [listed] = _project(
        _stdio("docs"),
        snapshot=None if seen is None else _snapshot(seen),
        waited=waited,
        enabled_tools=enabled_tools,
        disabled_tools=disabled_tools,
    )

    assert (listed["status"], listed["error"]) == ("disabled", None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("ready_servers")
async def test_waited_list_reports_filter_excluded_server_as_disabled(
    client: AppServerClient, config_dir: Path
) -> None:
    _write_user_config(
        config_dir,
        enabled_tools=["clientsrv_*"],
        mcp_servers=[{**SERVER, "name": "usersrv"}, {**SERVER, "name": "clientsrv"}],
    )

    before_wait = await client.request("mcp_local/servers/list", {})
    after_wait = await client.request("mcp_local/servers/list", {"wait": True})

    assert [
        (server["name"], server["status"], server["error"])
        for server in before_wait["servers"]
    ] == [("usersrv", "disabled", None), ("clientsrv", "starting", None)]
    assert [
        (server["name"], server["status"], server["error"])
        for server in after_wait["servers"]
    ] == [("usersrv", "disabled", None), ("clientsrv", "connected", None)]
