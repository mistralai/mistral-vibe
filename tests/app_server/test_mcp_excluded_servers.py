from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import tomllib
from types import SimpleNamespace
from typing import Any

import pytest
import tomli_w

from mistralai_vibe_local_harness.vibe import MCPToolFilter, ResolvedMCPCatalog
from mistralai_vibe_local_harness.vibe.plugins import RestoredPlugins
from tests.app_server import test_target_mcp_http as http_t
from tests.conftest import FakeConfigOrchestrator, build_test_vibe_config
from tests.stubs import fake_mcp_stdio_server
from vibe.app_server import _session_backend_port as port
from vibe.app_server._mcp_auth import MCPAuthenticationService
from vibe.app_server._plugin_mcp import PluginMCPCatalog
from vibe.app_server._plugins import (
    UnifiedPluginProvider,
    plugin_reload_notices,
    plugin_route_failure,
)
from vibe.app_server._target_mcp import TargetSessionMCP
from vibe.app_server._unified_permissions import ProvidedToolNames
from vibe.app_server.local import LocalHarnessHost, LocalHarnessOptions
from vibe.app_server.models import MCPSourceStatus
from vibe.app_server.protocol import SessionOptions
from vibe.core.skills.models import SkillScope
from vibe.core.tools.mcp.registry import MCPRegistry
from vibe.core.utils.matching import harness_mcp_server_prefix, namespace_excluded

_FAKE_MCP_SERVER = str(fake_mcp_stdio_server.__file__)


def _write_config(config_dir: Path, updates: dict[str, Any]) -> None:
    config_path = config_dir / "config.toml"
    config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    config.update(updates)
    config_path.write_text(tomli_w.dumps(config), encoding="utf-8")


async def _wait_for_mcp_discovery() -> None:
    tasks = [t for t in asyncio.all_tasks() if t.get_name() == "vibe-mcp-discovery"]
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def _failing_marker_script(tmp_path: Path, name: str) -> tuple[Path, Path]:
    marker = tmp_path / f"{name}-spawned.marker"
    script = tmp_path / f"{name}_fail.py"
    script.write_text(
        f"from pathlib import Path; import sys\n"
        f"Path({str(marker)!r}).write_text('spawned', encoding='utf-8')\n"
        f"sys.exit(1)\n",
        encoding="utf-8",
    )
    return script, marker


@pytest.mark.parametrize(
    ("server", "enabled", "disabled", "expected"),
    [
        ("usersrv", ["clientsrv_*"], [], True),
        ("usersrv", ["bash", "read_file"], [], True),
        ("my-server", ["other_*"], [], True),
        ("my-server", ["my_server_*"], [], False),
        ("1x", ["_1x_*"], [], False),
        ("usersrv", [], ["usersrv_*"], True),
        ("usersrv", [], ["*"], True),
        ("usersrv", [], ["usersrv_echo"], False),
        ("usersrv", ["*"], [], False),
        ("usersrv", ["*_echo"], [], False),
        ("usersrv", ["re:.*_echo"], [], False),
        ("usersrv", ["usersrv_echo"], [], False),
        ("usersrv", ["usersrv_echo"], ["usersrv_echo"], True),
        ("usersrv", ["usersrv_echo"], ["*_echo"], True),
        ("usersrv", ["usersrv_echo", "other_*"], ["re:usersrv_.*"], True),
        ("usersrv", ["usersrv_e*"], ["usersrv_e*"], True),
        ("usersrv", ["*"], ["usersrv_*"], True),
        ("usersrv", ["usersrv_echo", "usersrv_add"], ["usersrv_echo"], False),
        ("usersrv", ["usersrv_*"], ["usersrv_echo"], False),
        ("usersrv", ["*"], ["*_echo"], False),
        ("usersrv", ["re:usersrv_.*"], ["usersrv_echo"], False),
    ],
)
def test_namespace_excluded(
    server: str, enabled: list[str], disabled: list[str], expected: bool
) -> None:
    prefix = harness_mcp_server_prefix(server)
    assert namespace_excluded(prefix, enabled, disabled) is expected


@pytest.mark.asyncio
async def test_local_harness_skips_excluded_server_and_starts_on_reload(
    config_dir: Path, tmp_path: Path
) -> None:
    usersrv_log = tmp_path / "usersrv.log"
    clientsrv_log = tmp_path / "clientsrv.log"
    servers = [
        {
            "name": "usersrv",
            "transport": "stdio",
            "command": [sys.executable, _FAKE_MCP_SERVER, str(usersrv_log)],
        },
        {
            "name": "clientsrv",
            "transport": "stdio",
            "command": [sys.executable, _FAKE_MCP_SERVER, str(clientsrv_log)],
        },
    ]
    _write_config(
        config_dir, {"enabled_tools": ["clientsrv_*"], "mcp_servers": servers}
    )

    host = LocalHarnessHost()
    try:
        session = await host.start(
            LocalHarnessOptions(session_options=SessionOptions(cwd=str(tmp_path)))
        )
        try:
            await session.resources.runtime.wait_until_ready()
            await _wait_for_mcp_discovery()
            initial = {s.name: s for s in (await session.resources.mcp.read()).sources}
            assert clientsrv_log.exists()
            assert not usersrv_log.exists()
            assert initial["usersrv"].status is MCPSourceStatus.DISABLED

            _write_config(config_dir, {"enabled_tools": [], "mcp_servers": servers})
            await session.resources.config.reload()
            after = {s.name: s for s in (await session.resources.mcp.read()).sources}
            assert usersrv_log.exists()
            assert after["usersrv"].status is MCPSourceStatus.ENABLED
        finally:
            await session.close()
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_target_mcp_skips_excluded_http_server_and_connects_on_reconfigure(
    tmp_path: Path,
) -> None:
    calls: dict[str, list[str]] = {
        "https://usersrv.example/mcp": [],
        "https://clientsrv.example/mcp": [],
    }
    usersrv = http_t._srv("usersrv", "none", url="https://usersrv.example/mcp")
    clientsrv = http_t._srv("clientsrv", "none", url="https://clientsrv.example/mcp")

    def handler(req: Any) -> Any:
        body = json.loads(req.content)
        if "id" not in body:
            return http_t.MCP_HTTP.Response(202)
        method = body["method"]
        calls[str(req.url)].append(method)
        if method == "initialize":
            res: Any = {
                "protocolVersion": body["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "w", "version": "1"},
            }
        elif method == "tools/list":
            res = {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]}
        else:
            res = {"content": [{"type": "text", "text": "ok"}]}
        return http_t.MCP_HTTP.Response(
            200, json={"jsonrpc": "2.0", "id": body["id"], "result": res}
        )

    cfg = SimpleNamespace(
        enable_mcp=True,
        enabled_tools=("clientsrv_*",),
        disabled_tools=(),
        mcp_servers=(),
    )
    ctx: Any = SimpleNamespace(
        mcp_stdio_pool=None,
        mcp_client_info=None,
        http_transport_pool=None,
        mcp_discovery_flights=None,
        mcp_authentication=None,
        mcp_authorization_adapter=None,
        environment=None,
        workspace=None,
        mcp_authorization_provider=http_t._FakeAuth(),
        mcp_principal_scope="",
        plugin_mcp=SimpleNamespace(sources=list),
        mcp_catalog=port.ResolvedMCPCatalog("rev-1", (usersrv, clientsrv)),
        config_orchestrator=SimpleNamespace(config=cfg),
        mcp_cache_root=str(tmp_path / "cache"),
        mcp_enable_system_trust_store=False,
        mcp_client_certificate=None,
        mcp_user_agent="vibe-test",
        provided_names=ProvidedToolNames(),
    )
    mcp = TargetSessionMCP(
        ctx,
        "s-target",
        http_transport_pool=http_t._Pool(http_t.MCP_HTTP.MockTransport(handler)),
    )
    try:
        snap = await mcp.discover_pending()
        assert {s.name: s.status for s in snap.sources} == {
            "usersrv": "disabled",
            "clientsrv": "enabled",
        }
        assert calls["https://usersrv.example/mcp"] == []

        relaxed = ResolvedMCPCatalog(
            revision="rev-2", servers=mcp._catalog.servers, tool_filter=MCPToolFilter()
        )
        after = await mcp.reconfigure(
            relaxed,
            force_remote_discovery=False,
            port_catalog=port.ResolvedMCPCatalog("rev-2", (usersrv, clientsrv)),
        )
        assert {s.name: s.status for s in after.sources}["usersrv"] == "enabled"
        assert "tools/list" in calls["https://usersrv.example/mcp"]
    finally:
        await mcp.aclose()


@pytest.mark.asyncio
async def test_plugin_reload_suppresses_warning_only_for_excluded_mcp_source(
    tmp_path: Path,
) -> None:
    plugin_root = tmp_path / "plugins" / "demo-kit"
    plugin_root.mkdir(parents=True)
    (plugin_root / "plugin.json").write_text(
        json.dumps({
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "demo-kit",
            "version": "1.0.0",
            "description": "Test",
        }),
        encoding="utf-8",
    )
    mcp_json = plugin_root / "mcp.json"
    plugsrv_log = tmp_path / "plugsrv.log"

    def write_mcp(args: list[str]) -> None:
        mcp_json.write_text(
            json.dumps({
                "$schema": "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json",
                "mcpServers": {
                    "plugsrv": {"type": "stdio", "command": "python", "args": args}
                },
            }),
            encoding="utf-8",
        )

    write_mcp([_FAKE_MCP_SERVER, str(plugsrv_log)])
    config = build_test_vibe_config(
        enable_mcp=True,
        enabled_tools=[],
        enabled_plugins=["demo-kit"],
        plugin_paths=[str(tmp_path / "plugins")],
    )
    orchestrator = FakeConfigOrchestrator(config)
    provider = UnifiedPluginProvider(
        storage_root=tmp_path / "storage",
        workdir=tmp_path,
        installed_roots={"demo-kit": plugin_root},
        installed_scopes={"demo-kit": SkillScope.GLOBAL},
        plugin_mcp=PluginMCPCatalog(MCPRegistry(), MCPAuthenticationService()),
        config_orchestrator=orchestrator,
        builtin_plugin_roots=[],
    )
    restored = RestoredPlugins(snapshot=None, checkouts={"demo-kit": plugin_root})

    await provider.bind(restored, session_id="s-plugin")
    initial = provider.bound("s-plugin")
    assert initial is not None
    route = initial.snapshot.tool_routes[0]

    failing_script, failing_marker = _failing_marker_script(tmp_path, "plugsrv")
    write_mcp([str(failing_script)])
    await orchestrator.set_field("/enabled_tools", ["clientsrv_*"])
    await provider.bind(restored, session_id="s-plugin")
    excluded = provider.bound("s-plugin")
    assert excluded is not None
    assert not failing_marker.exists()
    assert plugin_reload_notices(excluded) == []
    failure = plugin_route_failure(excluded, route.group_name, route.function_name)
    assert failure is not None and "tool filters" in failure.message

    await orchestrator.set_field("/enabled_tools", [])
    await provider.bind(restored, session_id="s-plugin")
    failed = provider.bound("s-plugin")
    assert failed is not None
    assert failing_marker.exists()
    assert any(
        f"{route.group_name}.{route.function_name}" in n
        for n in plugin_reload_notices(failed)
    )
