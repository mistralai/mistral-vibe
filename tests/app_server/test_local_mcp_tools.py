"""The user's local MCP tools, listed and called with no session open."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
import json
from pathlib import Path
import socket
import subprocess
import sys
import tomllib
from typing import Any, Never

import pytest
import pytest_asyncio
import tomli_w

from mistralai_vibe_local_harness.vibe._mcp_models import (
    MCPHTTPStatusFailure,
    MCPRuntimeFailure,
)
from mistralai_vibe_local_harness.vibe._mcp_runtime import MCPRuntime
from vibe.app_server._dispatch import RequestFailure
from vibe.app_server._local_mcp_tools import (
    AUTHORIZATION_REQUIRED,
    MCP_DISABLED,
    SERVER_DISABLED,
    SERVER_UNAVAILABLE,
    TOOL_DENIED,
    TOOL_FAILED,
    UNAVAILABLE,
    UNKNOWN_SERVER,
    LocalMCPTools,
    LocalMCPToolsCallParams,
    _call_failure,  # pyright: ignore[reportPrivateUsage]
    tool_approval,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess, create_harness_server
from vibe.app_server.client import AppServerClient
from vibe.app_server.protocol import (
    AppServerResponseError,
    ClientInfo,
    ProtocolErrorCode,
)
from vibe.app_server.transport import memory_transport_pair
from vibe.core.config import VibeConfigSchema
from vibe.core.trusted_folders import trusted_folders_manager

RICH_SERVER = Path(__file__).parent / "fixtures" / "fake_rich_mcp_server.py"
CHART_SCHEMA = {
    "type": "object",
    "properties": {"title": {"title": "Title", "type": "string"}},
    "required": ["title"],
    "title": "chartArguments",
}


def _desktop_client_info() -> ClientInfo:
    return ClientInfo(name="vibe_desktop", version="1.8.0", entrypoint="desktop")


def _stdio(name: str, *args: str) -> dict[str, Any]:
    return {
        "name": name,
        "transport": "stdio",
        "command": sys.executable,
        "args": [*(args or (str(RICH_SERVER),))],
    }


def _write_user_config(config_dir: Path, **settings: Any) -> None:
    path = config_dir / "config.toml"
    document = tomllib.loads(path.read_text(encoding="utf-8"))
    document.update(settings)
    path.write_text(tomli_w.dumps(document), encoding="utf-8")


@pytest_asyncio.fixture
async def process(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> AsyncIterator[HarnessProcess]:
    async def no_session(*args: object, **kwargs: object) -> Never:
        raise AssertionError("Local MCP tools must not open a session")

    process = HarnessProcess(services=process_services)
    monkeypatch.setattr(process, "build_unified_session_context", no_session)
    try:
        yield process
    finally:
        await process.close()


@pytest_asyncio.fixture
async def client(process: HarnessProcess) -> AsyncIterator[AppServerClient]:
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport, transport_kind="in_process", process=process
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    try:
        await client.initialize(_desktop_client_info())
        await client.notify("initialized")
        yield client
    finally:
        await client.close()


async def _list(client: AppServerClient) -> dict[str, Any]:
    return await client.request("mcp_local/tools/list", {})


async def _call(
    client: AppServerClient, server: str, tool: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    return await client.request(
        "mcp_local/tools/call", {"server": server, "tool": tool, "arguments": arguments}
    )


async def _refused(
    client: AppServerClient, server: str, tool: str
) -> tuple[ProtocolErrorCode, Any]:
    with pytest.raises(AppServerResponseError) as refused:
        await _call(client, server, tool, {"text": "x"})
    return refused.value.error.code, refused.value.error.data


def _tools(listed: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    return {(tool["server"], tool["name"]): tool for tool in listed["tools"]}


@pytest.mark.asyncio
async def test_a_stdio_servers_tools_are_listed_with_their_approval_and_called(
    client: AppServerClient, config_dir: Path
) -> None:
    _write_user_config(
        config_dir,
        mcp_servers=[_stdio("rich")],
        tools={"rich_echo": {"permission": "always"}},
    )

    listed = await _list(client)
    called = await _call(client, "rich", "chart", {"title": "sales"})

    assert listed["unavailableServers"] == []
    assert _tools(listed)["rich", "chart"] == {
        "server": "rich",
        "name": "chart",
        "description": "Draw a chart.",
        "inputSchema": CHART_SCHEMA,
        "annotations": {"readOnlyHint": True},
        "approval": "ask",
    }
    assert {key: tool["approval"] for key, tool in _tools(listed).items()} == {
        ("rich", "chart"): "ask",
        ("rich", "echo"): "always",
        ("rich", "fail"): "ask",
        ("rich", "pid"): "ask",
    }
    # The server's CallToolResult, whole: not flattened to text.
    assert called == {
        "result": {
            "content": [{"type": "text", "text": "chart: sales"}],
            "structuredContent": {"title": "sales", "points": [1, 2, 3]},
            "_meta": {"ui": {"resourceUri": "ui://rich/chart"}},
            "isError": False,
        }
    }


@pytest.mark.asyncio
async def test_a_tool_error_is_the_servers_result_not_a_refusal(
    client: AppServerClient, config_dir: Path
) -> None:
    _write_user_config(config_dir, mcp_servers=[_stdio("rich")])

    called = await _call(client, "rich", "fail", {"reason": "no data"})

    assert called == {
        "result": {"content": [{"type": "text", "text": "no data"}], "isError": True}
    }


@pytest.mark.asyncio
async def test_the_servers_run_on_the_shared_stdio_pool(
    client: AppServerClient, config_dir: Path
) -> None:
    _write_user_config(config_dir, mcp_servers=[_stdio("rich")])

    await _list(client)
    first = await _call(client, "rich", "pid", {})
    second = await _call(client, "rich", "pid", {})

    # One pooled subprocess serves both calls.
    assert first == second
    assert first["result"]["isError"] is False


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def http_server() -> Iterator[str]:
    port = _free_port()
    process = subprocess.Popen(
        [sys.executable, str(RICH_SERVER), "http", str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(200):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.1).close()
                break
            except OSError:
                if process.poll() is not None:
                    raise RuntimeError("The HTTP MCP server exited") from None
                import time

                time.sleep(0.05)
        else:
            raise RuntimeError("The HTTP MCP server did not start")
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        process.terminate()
        process.wait(timeout=10)


@pytest.mark.asyncio
async def test_an_http_servers_tools_are_listed_and_called(
    client: AppServerClient, config_dir: Path, http_server: str
) -> None:
    _write_user_config(
        config_dir,
        mcp_servers=[
            {"name": "remote", "transport": "streamable-http", "url": http_server}
        ],
    )

    listed = await _list(client)
    called = await _call(client, "remote", "chart", {"title": "q3"})

    assert sorted(_tools(listed)) == [
        ("remote", "chart"),
        ("remote", "echo"),
        ("remote", "fail"),
        ("remote", "pid"),
    ]
    assert called["result"]["structuredContent"] == {"title": "q3", "points": [1, 2, 3]}
    assert called["result"]["_meta"] == {"ui": {"resourceUri": "ui://rich/chart"}}


def _install_plugin(config_dir: Path, name: str, server: str) -> None:
    root = config_dir / "plugins" / name
    root.mkdir(parents=True)
    (root / "plugin.json").write_text(
        json.dumps({
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": name,
            "version": "1.0.0",
            "description": "Charts.",
        }),
        encoding="utf-8",
    )
    (root / "mcp.json").write_text(
        json.dumps({
            "$schema": "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json",
            "mcpServers": {
                server: {
                    "type": "stdio",
                    # A plugin names a bare executable: the test's own Python.
                    "command": Path(sys.executable).name,
                    "args": [str(RICH_SERVER)],
                }
            },
        }),
        encoding="utf-8",
    )


@pytest.mark.asyncio
async def test_a_local_plugins_server_is_listed_and_called_under_its_catalog_name(
    client: AppServerClient, config_dir: Path
) -> None:
    _install_plugin(config_dir, "chart-kit", "charts")
    _write_user_config(config_dir, tools={"charts_echo": {"permission": "always"}})

    listed = await _list(client)
    called = await _call(client, "charts", "echo", {"text": "hi"})

    assert {key: tool["approval"] for key, tool in _tools(listed).items()} == {
        ("charts", "chart"): "ask",
        ("charts", "echo"): "always",
        ("charts", "fail"): "ask",
        ("charts", "pid"): "ask",
    }
    assert called["result"]["content"] == [{"type": "text", "text": "echo: hi"}]


@pytest.mark.asyncio
async def test_with_mcp_turned_off_nothing_is_listed_and_calls_are_refused(
    client: AppServerClient, config_dir: Path
) -> None:
    _install_plugin(config_dir, "chart-kit", "charts")
    _write_user_config(config_dir, mcp_servers=[_stdio("rich")], enable_mcp=False)

    listed = await _list(client)
    code, data = await _refused(client, "rich", "echo")

    assert listed == {"tools": [], "unavailableServers": []}
    assert code is ProtocolErrorCode.FORBIDDEN
    assert data == {"code": MCP_DISABLED}


@pytest.mark.asyncio
async def test_a_projects_server_is_never_listed_or_called(
    client: AppServerClient, config_dir: Path, tmp_working_directory: Path
) -> None:
    trusted_folders_manager.add_trusted(tmp_working_directory)
    project_config = tmp_working_directory / ".vibe" / "config.toml"
    project_config.parent.mkdir()
    project_config.write_text(
        tomli_w.dumps({"mcp_servers": [_stdio("from_repo")]}), encoding="utf-8"
    )
    _install_plugin(tmp_working_directory / ".vibe", "repo-kit", "repo_charts")
    _write_user_config(config_dir, mcp_servers=[_stdio("rich")])

    listed = await _list(client)
    code, data = await _refused(client, "from_repo", "echo")

    assert {server for server, _ in _tools(listed)} == {"rich"}
    assert code is ProtocolErrorCode.NOT_FOUND
    assert data == {"code": UNKNOWN_SERVER}


@pytest.mark.asyncio
async def test_a_failing_server_neither_hides_nor_breaks_the_others(
    client: AppServerClient, config_dir: Path
) -> None:
    _write_user_config(
        config_dir,
        mcp_servers=[
            {
                "name": "broken",
                "transport": "stdio",
                "command": sys.executable,
                "args": ["-c", "import sys; sys.exit(3)"],
                "startup_timeout_sec": 5,
            },
            _stdio("rich"),
        ],
    )

    listed = await _list(client)
    called = await _call(client, "rich", "echo", {"text": "still here"})
    code, data = await _refused(client, "broken", "echo")

    assert {server for server, _ in _tools(listed)} == {"rich"}
    assert listed["unavailableServers"] == [{"name": "broken", "status": "unavailable"}]
    assert called["result"]["content"] == [{"type": "text", "text": "echo: still here"}]
    assert code is ProtocolErrorCode.CONFLICT
    assert data == {"code": SERVER_UNAVAILABLE}


@pytest.mark.asyncio
async def test_a_tool_set_to_never_or_turned_off_is_not_listed_and_is_refused(
    client: AppServerClient, config_dir: Path
) -> None:
    _write_user_config(
        config_dir,
        mcp_servers=[{**_stdio("rich"), "disabled_tools": ["fail"]}],
        tools={"rich_echo": {"permission": "never"}},
    )

    listed = await _list(client)
    never = await _refused(client, "rich", "echo")
    turned_off = await _refused(client, "rich", "fail")

    assert sorted(_tools(listed)) == [("rich", "chart"), ("rich", "pid")]
    assert never == (ProtocolErrorCode.FORBIDDEN, {"code": TOOL_DENIED})
    assert turned_off == (ProtocolErrorCode.FORBIDDEN, {"code": TOOL_DENIED})


@pytest.mark.asyncio
async def test_a_server_waiting_for_a_sign_in_is_reported_and_its_calls_refused(
    client: AppServerClient, config_dir: Path, http_server: str
) -> None:
    _write_user_config(
        config_dir,
        mcp_servers=[
            {
                "name": "remote",
                "transport": "streamable-http",
                "url": http_server,
                "auth": {"type": "oauth"},
            }
        ],
    )

    listed = await _list(client)
    code, data = await _refused(client, "remote", "echo")

    assert listed == {
        "tools": [],
        "unavailableServers": [{"name": "remote", "status": "needs_auth"}],
    }
    assert code is ProtocolErrorCode.UNAUTHORIZED
    assert data == {"code": AUTHORIZATION_REQUIRED}


@pytest.mark.parametrize(
    ("tools", "expected"),
    [
        ({}, "ask"),
        ({"rich_echo": {"permission": "ask"}}, "ask"),
        ({"rich_echo": {"permission": "always"}}, "always"),
        ({"rich_echo": {"permission": "never"}}, None),
        ({"rich_chart": {"permission": "always"}}, "ask"),
    ],
)
def test_a_tools_approval_is_vibes_permission_for_its_config_name(
    tools: dict[str, Any], expected: str | None
) -> None:
    config = VibeConfigSchema.model_validate({"tools": tools})

    assert tool_approval(config, "rich", "echo") == expected


def test_only_unsent_stdio_calls_are_reclassified_as_unavailable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    params = LocalMCPToolsCallParams(server="rich", tool="echo", arguments={})
    never_sent = MCPRuntimeFailure("mcp_transport_disconnected", "backing off")
    never_sent.before_call_step = "initialize"
    forbidden = MCPHTTPStatusFailure(403, "MCP initialize failed with an HTTP error")
    forbidden.before_call_step = "initialize"
    cut_off = MCPRuntimeFailure("mcp_transport_disconnected", "private-error-payload")

    refused = _call_failure(params, never_sent, stdio=True)
    refused_by_http = _call_failure(params, forbidden, stdio=False)
    failed = _call_failure(params, cut_off, stdio=True)

    assert refused.code is ProtocolErrorCode.CONFLICT
    assert refused.data == {
        "code": SERVER_UNAVAILABLE,
        "mcpCode": "mcp_transport_disconnected",
    }
    assert str(refused) == (
        "The MCP server 'rich' could not take the call (mcp_transport_disconnected)"
    )
    assert "private-error-payload" not in caplog.text
    assert refused_by_http.code is ProtocolErrorCode.INTERNAL_ERROR
    assert refused_by_http.data == {"code": TOOL_FAILED, "mcpCode": "mcp_http_error"}
    assert failed.code is ProtocolErrorCode.INTERNAL_ERROR
    assert failed.data == {"code": TOOL_FAILED, "mcpCode": "mcp_transport_disconnected"}


@pytest.mark.asyncio
async def test_concurrent_calls_share_one_runtime(
    client: AppServerClient, config_dir: Path, process_services: ProcessServices
) -> None:
    _write_user_config(config_dir, mcp_servers=[_stdio("rich")])

    results = await asyncio.gather(
        *(_call(client, "rich", "echo", {"text": str(index)}) for index in range(4))
    )

    assert [result["result"]["content"][0]["text"] for result in results] == [
        f"echo: {index}" for index in range(4)
    ]
    pool = process_services.mcp_stdio_pool.pool()
    assert len(pool._connections) == 1  # pyright: ignore[reportPrivateUsage]


@pytest.mark.asyncio
async def test_a_server_that_dies_mid_call_is_a_tool_failure_with_its_mcp_code(
    client: AppServerClient, config_dir: Path
) -> None:
    marker = "do-not-leak-0f3a"
    _write_user_config(
        config_dir, mcp_servers=[_stdio("rich", str(RICH_SERVER), "crash", marker)]
    )

    with pytest.raises(AppServerResponseError) as failed:
        await _call(client, "rich", "crash", {})

    error = failed.value.error
    assert error.code is ProtocolErrorCode.INTERNAL_ERROR
    assert error.data == {"code": TOOL_FAILED, "mcpCode": "mcp_transport_disconnected"}
    assert marker not in json.dumps({"message": error.message, "data": error.data})
    assert sys.executable not in error.message


@pytest.mark.asyncio
async def test_a_server_that_dies_mid_call_starts_again_at_a_later_call(
    client: AppServerClient,
    config_dir: Path,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = 10.0
    monkeypatch.setattr(process_services.mcp_stdio_pool.pool(), "_clock", lambda: now)
    record = config_dir / "side-effects"
    _write_user_config(
        config_dir,
        mcp_servers=[
            _stdio("rich", str(RICH_SERVER), "crash", "--record", str(record))
        ],
    )
    first = await _call(client, "rich", "pid", {})
    with pytest.raises(AppServerResponseError) as interrupted:
        await _call(client, "rich", "crash", {})
    refused = await _refused(client, "rich", "echo")
    now += 1
    called = await _call(client, "rich", "echo", {"text": "back"})
    second = await _call(client, "rich", "pid", {})

    assert interrupted.value.error.data == {
        "code": TOOL_FAILED,
        "mcpCode": "mcp_transport_disconnected",
    }
    assert refused == (
        ProtocolErrorCode.CONFLICT,
        {"code": SERVER_UNAVAILABLE, "mcpCode": "mcp_transport_disconnected"},
    )
    assert record.read_text().splitlines() == [first["result"]["content"][0]["text"]]
    assert first != second
    assert called["result"]["content"] == [{"type": "text", "text": "echo: back"}]
    assert "private-child-stderr" not in caplog.text
    assert str(record) not in caplog.text
    assert "mcp_transport_disconnected" in caplog.text


@pytest.mark.asyncio
async def test_a_server_that_never_starts_does_not_hide_the_others(
    client: AppServerClient, config_dir: Path
) -> None:
    _write_user_config(
        config_dir,
        mcp_servers=[
            {
                "name": "hung",
                "transport": "stdio",
                "command": sys.executable,
                "args": ["-c", "import time; time.sleep(60)"],
                "startup_timeout_sec": 3,
            },
            _stdio("rich"),
        ],
    )

    first = await _list(client)
    # Not contacted again: a second wait for its start-up would take 3 s.
    again = await asyncio.wait_for(_list(client), timeout=2.5)

    for listed in (first, again):
        assert {server for server, _ in _tools(listed)} == {"rich"}
        assert listed["unavailableServers"] == [
            {"name": "hung", "status": "unavailable"}
        ]


@pytest.mark.asyncio
async def test_closed_tools_refuse_and_dropped_ones_open_again(
    client: AppServerClient, config_dir: Path, process: HarnessProcess
) -> None:
    _write_user_config(config_dir, mcp_servers=[_stdio("rich")])
    tools = process.new_local_mcp_tools(_desktop_client_info)
    params = LocalMCPToolsCallParams(
        server="rich", tool="echo", arguments={"text": "a"}
    )

    await tools.call_tool(params)
    first = _runtime_of(tools)
    await tools.drop_runtime()
    reopened = await tools.list_tools()
    second = _runtime_of(tools)
    await tools.aclose()
    with pytest.raises(RequestFailure) as refused:
        await tools.call_tool(params)

    assert first is not None
    with pytest.raises(MCPRuntimeFailure, match="closed"):
        await first.server_tools("rich")
    assert second is not None
    assert second is not first
    assert {tool.name for tool in reopened.tools} == {"chart", "echo", "fail", "pid"}
    assert refused.value.data == {"code": UNAVAILABLE}


def _runtime_of(tools: LocalMCPTools) -> MCPRuntime | None:
    current = tools._current  # pyright: ignore[reportPrivateUsage]
    return None if current is None else current.runtime


@pytest.mark.asyncio
async def test_a_call_survives_a_settings_change_that_opens_a_new_runtime(
    config_dir: Path, process: HarnessProcess
) -> None:
    _write_user_config(
        config_dir, mcp_servers=[_stdio("rich", str(RICH_SERVER), "slow")]
    )
    tools = process.new_local_mcp_tools(_desktop_client_info)
    await tools.list_tools()
    first = _runtime_of(tools)

    call = asyncio.create_task(
        tools.call_tool(
            LocalMCPToolsCallParams(server="rich", tool="slow", arguments={"text": "a"})
        )
    )
    await asyncio.sleep(0.3)
    _write_user_config(config_dir, enable_system_trust_store=False)
    relisted = await tools.list_tools()
    second = _runtime_of(tools)
    still_open = await first.server_tools("rich") if first is not None else ()
    called = await call
    await tools.aclose()

    assert second is not None
    assert second is not first
    assert {tool.remote_name for tool in still_open} >= {"slow"}
    assert called.result.content[0]["text"] == "slow: a"
    assert {tool.name for tool in relisted.tools} >= {"slow"}
    assert first is not None
    with pytest.raises(MCPRuntimeFailure, match="closed"):
        await first.server_tools("rich")


@pytest.mark.asyncio
async def test_turning_mcp_off_releases_the_servers(
    config_dir: Path, process: HarnessProcess
) -> None:
    _write_user_config(config_dir, mcp_servers=[_stdio("rich")])
    tools = process.new_local_mcp_tools(_desktop_client_info)
    await tools.list_tools()
    opened = _runtime_of(tools)

    _write_user_config(config_dir, enable_mcp=False)
    listed = await tools.list_tools()

    assert listed.tools == []
    assert _runtime_of(tools) is None
    assert opened is not None
    with pytest.raises(MCPRuntimeFailure, match="closed"):
        await opened.server_tools("rich")


@pytest.mark.asyncio
async def test_a_call_to_a_turned_off_server_is_refused_without_opening_it(
    config_dir: Path, process: HarnessProcess
) -> None:
    _write_user_config(config_dir, mcp_servers=[{**_stdio("rich"), "disabled": True}])
    tools = process.new_local_mcp_tools(_desktop_client_info)

    with pytest.raises(RequestFailure) as refused:
        await tools.call_tool(
            LocalMCPToolsCallParams(server="rich", tool="echo", arguments={"text": "a"})
        )

    assert refused.value.code is ProtocolErrorCode.FORBIDDEN
    assert refused.value.data == {"code": SERVER_DISABLED}
    assert _runtime_of(tools) is None


@pytest.mark.asyncio
async def test_a_listing_from_cached_tools_refreshes_old_ones_in_the_background(
    config_dir: Path, process: HarnessProcess, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.app_server import _unified_harness_backend_adapter as adapter

    _write_user_config(config_dir, mcp_servers=[_stdio("rich")])
    discovered = process.new_local_mcp_tools(_desktop_client_info)
    await discovered.list_tools()
    await discovered.aclose()
    monkeypatch.setattr(adapter, "_MCP_DESCRIPTOR_REFRESH_AFTER_S", 0)
    tools = process.new_local_mcp_tools(_desktop_client_info)

    listed = await tools.list_tools()
    current = tools._current  # pyright: ignore[reportPrivateUsage]
    assert current is not None
    refresh = current.refresh
    assert refresh is not None
    await refresh
    await tools.aclose()

    assert {tool.name for tool in listed.tools} == {"chart", "echo", "fail", "pid"}
    assert not current.runtime.discovery_due


@pytest.mark.asyncio
async def test_closing_closes_a_released_runtime_a_call_still_uses(
    config_dir: Path, process: HarnessProcess
) -> None:
    _write_user_config(
        config_dir, mcp_servers=[_stdio("rich", str(RICH_SERVER), "slow")]
    )
    tools = process.new_local_mcp_tools(_desktop_client_info)
    await tools.list_tools()
    released = _runtime_of(tools)
    call = asyncio.create_task(
        tools.call_tool(
            LocalMCPToolsCallParams(server="rich", tool="slow", arguments={"text": "a"})
        )
    )
    await asyncio.sleep(0.3)

    await tools.drop_runtime()
    await tools.aclose()
    assert released is not None
    with pytest.raises(MCPRuntimeFailure, match="closed"):
        await released.server_tools("rich")
    await asyncio.gather(call, return_exceptions=True)


def _hold_close(runtime: MCPRuntime, monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """Holds ``runtime``'s close until the returned event is set."""
    release = asyncio.Event()
    close = runtime.aclose

    async def held() -> None:
        await release.wait()
        await close()

    monkeypatch.setattr(runtime, "aclose", held)
    return release


@pytest.mark.asyncio
async def test_a_release_cancelled_while_closing_still_closes_the_servers(
    config_dir: Path, process: HarnessProcess, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_user_config(config_dir, mcp_servers=[_stdio("rich")])
    tools = process.new_local_mcp_tools(_desktop_client_info)
    await tools.list_tools()
    released = _runtime_of(tools)
    assert released is not None
    release = _hold_close(released, monkeypatch)

    dropping = asyncio.create_task(tools.drop_runtime())
    await asyncio.sleep(0.1)
    dropping.cancel()
    await asyncio.gather(dropping, return_exceptions=True)
    release.set()
    await tools.aclose()

    with pytest.raises(MCPRuntimeFailure, match="closed"):
        await released.server_tools("rich")


@pytest.mark.asyncio
async def test_a_request_cancelled_while_an_old_runtime_closes_gives_its_runtime_back(
    config_dir: Path, process: HarnessProcess, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_user_config(config_dir, mcp_servers=[_stdio("rich")])
    tools = process.new_local_mcp_tools(_desktop_client_info)
    await tools.list_tools()
    old = _runtime_of(tools)
    assert old is not None
    release = _hold_close(old, monkeypatch)

    _write_user_config(config_dir, enable_system_trust_store=False)
    listing = asyncio.create_task(tools.list_tools())
    await asyncio.sleep(0.3)
    new = _runtime_of(tools)
    listing.cancel()
    await asyncio.gather(listing, return_exceptions=True)
    release.set()
    await tools.drop_runtime()

    assert new is not None
    assert new is not old
    with pytest.raises(MCPRuntimeFailure, match="closed"):
        await new.server_tools("rich")


@pytest.mark.asyncio
async def test_a_connection_close_cancelled_halfway_can_close_again(
    config_dir: Path, process: HarnessProcess, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_user_config(config_dir, mcp_servers=[_stdio("rich")])
    tools = process.new_local_mcp_tools(_desktop_client_info)
    await tools.list_tools()
    opened = _runtime_of(tools)
    assert opened is not None
    release = _hold_close(opened, monkeypatch)

    closing = asyncio.create_task(tools.aclose())
    await asyncio.sleep(0.1)
    closing.cancel()
    await asyncio.gather(closing, return_exceptions=True)
    release.set()
    await tools.aclose()

    with pytest.raises(MCPRuntimeFailure, match="closed"):
        await opened.server_tools("rich")
