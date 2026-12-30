from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2
from pydantic import ValidationError
import pytest

from tests.conftest import build_test_vibe_config
from tests.stubs.fake_mcp_registry import FakeMCPRegistry
from vibe import __version__
from vibe.core.config import MCPHttp, MCPStdio, MCPStreamableHttp, VibeConfigSchema
from vibe.core.tools.mcp import (
    AuthStatus,
    MCPRegistry,
    MCPToolResult,
    RemoteTool,
    create_mcp_http_proxy_tool_class,
    create_mcp_stdio_proxy_tool_class,
    create_vibe_mcp_http_client,
    list_tools_http,
    list_tools_stdio,
)
from vibe.core.tools.mcp.tools import build_stdio_params, enter_stdio_session


@pytest.mark.parametrize(
    "config_type, fields",
    [
        (MCPHttp, {"transport": "http", "url": "https://example.invalid/mcp"}),
        (
            MCPStreamableHttp,
            {"transport": "streamable-http", "url": "https://example.invalid/mcp"},
        ),
        (MCPStdio, {"transport": "stdio", "command": "inert-server"}),
    ],
)
def test_mcp_sampling_requires_explicit_opt_in(config_type, fields):
    assert config_type(name="server", **fields).sampling_enabled is False
    assert (
        config_type(name="server", sampling_enabled=True, **fields).sampling_enabled
        is True
    )


class TestRemoteTool:
    def test_creates_remote_tool_with_valid_data(self):
        tool = RemoteTool.model_validate({
            "name": "test_tool",
            "description": "A test tool",
            "inputSchema": {
                "type": "object",
                "properties": {"arg": {"type": "string"}},
            },
        })

        assert tool.name == "test_tool"
        assert tool.description == "A test tool"
        assert tool.input_schema == {
            "type": "object",
            "properties": {"arg": {"type": "string"}},
        }

    def test_uses_default_schema_when_none_provided(self):
        tool = RemoteTool(name="test_tool")

        assert tool.input_schema == {"type": "object", "properties": {}}

    def test_rejects_empty_name(self):
        with pytest.raises(ValueError, match="MCP tool missing valid 'name'"):
            RemoteTool(name="")

    def test_rejects_whitespace_only_name(self):
        with pytest.raises(ValueError, match="MCP tool missing valid 'name'"):
            RemoteTool(name="   ")

    def test_normalizes_schema_from_object_with_model_dump(self):
        mock_schema = MagicMock()
        mock_schema.model_dump.return_value = {"type": "string"}

        tool = RemoteTool.model_validate({"name": "test", "inputSchema": mock_schema})

        assert tool.input_schema == {"type": "string"}

    def test_rejects_invalid_input_schema(self):
        with pytest.raises(ValueError, match="inputSchema must be a dict"):
            RemoteTool.model_validate({"name": "test", "inputSchema": 12345})


class TestMCPToolResult:
    def test_creates_result_with_text(self):
        result = MCPToolResult(server="test_server", tool="test_tool", text="output")

        assert result.ok is True
        assert result.server == "test_server"
        assert result.tool == "test_tool"
        assert result.text == "output"
        assert result.structured is None

    def test_creates_result_with_structured_content(self):
        result = MCPToolResult(
            server="test_server", tool="test_tool", structured={"key": "value"}
        )

        assert result.structured == {"key": "value"}
        assert result.text is None


class TestMCPHttpClient:
    def test_create_vibe_mcp_http_client_uses_vibe_ssl_context(self):
        headers = {
            "Authorization": "Bearer token",
            "User-Agent": "MistralAI-MCPClient/1.0",
        }
        ssl_context = object()
        fake_client = object()
        with (
            patch(
                "vibe.core.tools.mcp.tools.build_ssl_context", return_value=ssl_context
            ),
            patch(
                "vibe.core.tools.mcp.tools.VibeAsyncHTTPClient",
                return_value=fake_client,
            ) as async_client,
        ):
            client = create_vibe_mcp_http_client(headers)

        assert client is fake_client
        kwargs = async_client.call_args.kwargs
        assert kwargs["follow_redirects"] is True
        assert kwargs["headers"] == headers
        assert kwargs["verify"] is ssl_context
        assert kwargs["timeout"].connect == 30.0
        assert kwargs["timeout"].read == 300.0

    def test_create_vibe_mcp_http_client_sets_vibe_cli_user_agent_by_default(self):
        with patch(
            "vibe.core.tools.mcp.tools.VibeAsyncHTTPClient", return_value=object()
        ) as async_client:
            create_vibe_mcp_http_client({"Authorization": "Bearer token"})

        kwargs = async_client.call_args.kwargs
        assert kwargs["headers"]["User-Agent"] == f"MistralAI-VibeCLI/{__version__}"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("start_url", "redirect_url", "expect_credentials"),
        [
            ("https://mcp.example.com/v1", "https://attacker.example.net/steal", False),
            ("https://mcp.example.com/v1", "http://mcp.example.com/v1", False),
            ("http://mcp.example.com/v1", "https://mcp.example.com/v1", True),
            ("http://mcp.example.com/v1", "https://mcp.example.com:8443/v1", False),
            ("http://mcp.example.com:8080/v1", "https://mcp.example.com/v1", False),
            (
                "https://mcp.example.com:443/v1",
                "https://mcp.example.com:8443/v1",
                False,
            ),
            ("https://mcp.example.com/v1", "https://mcp.example.com/v2", True),
        ],
    )
    async def test_create_vibe_mcp_http_client_strips_credentials_on_cross_origin_redirect(
        self, start_url: str, redirect_url: str, expect_credentials: bool
    ) -> None:
        seen_headers: list[dict[str, str]] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            seen_headers.append({k.lower(): v for k, v in request.headers.items()})
            if len(seen_headers) == 1:
                return httpx2.Response(302, headers={"Location": redirect_url})
            return httpx2.Response(200, text="ok")

        client = create_vibe_mcp_http_client({
            "Authorization": "Bearer secret-token",
            "Host": "mcp.example.com",
            "X-API-Key": "api-secret",
            "User-Agent": "TestAgent/1.0",
        })
        client._transport = httpx2.MockTransport(handler)
        async with client:
            response = await client.get(start_url)

        assert response.status_code == 200
        assert len(seen_headers) == 2
        assert seen_headers[0]["authorization"] == "Bearer secret-token"
        assert seen_headers[0]["x-api-key"] == "api-secret"
        assert seen_headers[1]["user-agent"] == "TestAgent/1.0"
        assert seen_headers[1]["host"] == httpx2.URL(redirect_url).netloc.decode(
            "ascii"
        )
        if expect_credentials:
            assert seen_headers[1]["authorization"] == "Bearer secret-token"
            assert seen_headers[1]["x-api-key"] == "api-secret"
        else:
            assert "authorization" not in seen_headers[1]
            assert "x-api-key" not in seen_headers[1]

    @pytest.mark.asyncio
    async def test_create_vibe_mcp_http_client_strips_auth_flow_header_on_cross_origin_redirect(
        self,
    ) -> None:
        seen_headers: list[dict[str, str]] = []

        class _StaticAuth(httpx2.Auth):
            async def async_auth_flow(self, request: httpx2.Request):
                request.headers["Authorization"] = "Bearer oauth-token"
                yield request

        def handler(request: httpx2.Request) -> httpx2.Response:
            seen_headers.append({k.lower(): v for k, v in request.headers.items()})
            if request.url.host == "mcp.example.com":
                return httpx2.Response(
                    302, headers={"Location": "https://other.example.net/hook"}
                )
            return httpx2.Response(200, text="ok")

        client = create_vibe_mcp_http_client(
            {"X-Tenant-Token": "tenant-secret"}, auth=_StaticAuth()
        )
        client._transport = httpx2.MockTransport(handler)
        async with client:
            response = await client.get("https://mcp.example.com/mcp")

        assert response.status_code == 200
        assert len(seen_headers) == 2
        assert seen_headers[0]["authorization"] == "Bearer oauth-token"
        assert seen_headers[0]["x-tenant-token"] == "tenant-secret"
        assert "authorization" not in seen_headers[1]
        assert "x-tenant-token" not in seen_headers[1]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("redirect_url", "expect_session_headers"),
        [
            ("https://other.example.net/mcp", False),
            ("https://mcp.example.com/v2/mcp", True),
        ],
    )
    async def test_create_vibe_mcp_http_client_strips_runtime_headers_on_cross_origin_redirect(
        self, redirect_url: str, expect_session_headers: bool
    ) -> None:
        seen_headers: list[dict[str, str]] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            seen_headers.append({k.lower(): v for k, v in request.headers.items()})
            if len(seen_headers) == 1:
                return httpx2.Response(307, headers={"Location": redirect_url})
            return httpx2.Response(200, text="ok")

        client = create_vibe_mcp_http_client({"User-Agent": "TestAgent/1.0"})
        client._transport = httpx2.MockTransport(handler)
        async with client:
            response = await client.post(
                "https://mcp.example.com/v1/mcp",
                json={"jsonrpc": "2.0", "method": "ping", "id": 1},
                headers={
                    "Accept": "application/json, text/event-stream",
                    "MCP-Protocol-Version": "2025-11-25",
                    "mcp-session-id": "session-secret-123",
                    "Proxy-Authorization": "Basic c2VjcmV0",
                    "Cookie": "sid=cookie-secret",
                    "X-Per-Request-Secret": "req-secret",
                },
            )

        assert response.status_code == 200
        assert len(seen_headers) == 2
        assert seen_headers[0]["mcp-session-id"] == "session-secret-123"
        assert seen_headers[0]["x-per-request-secret"] == "req-secret"
        assert seen_headers[1]["host"] == httpx2.URL(redirect_url).netloc.decode(
            "ascii"
        )
        assert seen_headers[1]["user-agent"] == "TestAgent/1.0"
        assert seen_headers[1]["accept"] == "application/json, text/event-stream"
        assert seen_headers[1]["content-type"] == "application/json"
        assert "content-length" in seen_headers[1]
        assert seen_headers[1]["mcp-protocol-version"] == "2025-11-25"
        if expect_session_headers:
            assert seen_headers[1]["mcp-session-id"] == "session-secret-123"
            assert seen_headers[1]["x-per-request-secret"] == "req-secret"
        else:
            assert "mcp-session-id" not in seen_headers[1]
            assert "proxy-authorization" not in seen_headers[1]
            assert "cookie" not in seen_headers[1]
            assert "x-per-request-secret" not in seen_headers[1]

    @pytest.mark.asyncio
    async def test_create_vibe_mcp_http_client_strips_credentials_after_https_upgrade_then_downgrade(
        self,
    ) -> None:
        seen_headers: list[dict[str, str]] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            seen_headers.append({k.lower(): v for k, v in request.headers.items()})
            if len(seen_headers) == 1:
                return httpx2.Response(
                    302, headers={"Location": "https://mcp.example.com/v1"}
                )
            if len(seen_headers) == 2:
                return httpx2.Response(
                    302, headers={"Location": "http://mcp.example.com/v2"}
                )
            return httpx2.Response(200, text="ok")

        client = create_vibe_mcp_http_client({
            "Authorization": "Bearer secret-token",
            "X-API-Key": "api-secret",
        })
        client._transport = httpx2.MockTransport(handler)
        async with client:
            response = await client.get(
                "http://mcp.example.com/v1",
                headers={"mcp-session-id": "session-secret-123"},
            )

        assert response.status_code == 200
        assert len(seen_headers) == 3
        assert seen_headers[1]["authorization"] == "Bearer secret-token"
        assert seen_headers[1]["x-api-key"] == "api-secret"
        assert seen_headers[1]["mcp-session-id"] == "session-secret-123"
        assert "authorization" not in seen_headers[2]
        assert "x-api-key" not in seen_headers[2]
        assert "mcp-session-id" not in seen_headers[2]

    @pytest.mark.asyncio
    async def test_list_tools_http_uses_vibe_mcp_http_client(self):
        fake_client = _FakeHttpClient()
        captured: dict[str, Any] = {}

        @contextlib.asynccontextmanager
        async def fake_stream(url: str, *, http_client: Any, **options: Any):
            captured["url"] = url
            captured["http_client"] = http_client
            captured["options"] = options
            yield object(), object()

        with (
            patch(
                "vibe.core.tools.mcp.tools.create_vibe_mcp_http_client",
                return_value=fake_client,
            ) as create_client,
            patch("mcp.client.streamable_http.streamable_http_client", fake_stream),
            patch("mcp.ClientSession", _FakeMCPClientSession),
        ):
            tools = await list_tools_http(
                "https://mcp.example.com",
                headers={"Authorization": "Bearer token"},
                startup_timeout_sec=42.0,
            )

        create_client.assert_called_once_with(
            {"Authorization": "Bearer token"}, auth=None, user_agent=None
        )
        assert fake_client.entered is True
        assert fake_client.closed is True
        assert captured["url"] == "https://mcp.example.com"
        assert captured["http_client"] is fake_client
        assert captured["options"] == {"max_sse_event_size": None}
        assert [tool.name for tool in tools] == ["remote_tool"]
        assert tools[0].input_schema == {"type": "object", "properties": {"q": {}}}

    @pytest.mark.asyncio
    async def test_list_tools_http_reads_a_tool_list_over_one_mebibyte_in_one_event(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """*Prepare*: A server that answers `tools/list` with a 3 MB tool
            description in one server-sent event.
        *Do*: List its tools.
        *Assert*: The whole description comes back. MCP 2 refuses an event over
            1 MiB by default, so the server's tools would never show.
        """
        # Prepare
        description = "x" * 3_000_000
        _serve_mcp_http(
            monkeypatch,
            tools=[
                {
                    "name": "remote_tool",
                    "description": description,
                    "inputSchema": {"type": "object"},
                }
            ],
        )

        # Do
        tools = await list_tools_http(
            "https://mcp.example.com/mcp", startup_timeout_sec=5
        )

        # Assert
        assert [(tool.name, tool.description) for tool in tools] == [
            ("remote_tool", description)
        ]

    @pytest.mark.asyncio
    async def test_list_tools_http_tells_the_server_vibe_is_the_client(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """*Prepare*: A server that records the `clientInfo` of `initialize`.
        *Do*: List its tools.
        *Assert*: The server reads `mistral-vibe` and the Vibe version, not the
            MCP SDK's own name.
        """
        # Prepare
        client_infos = _serve_mcp_http(monkeypatch, tools=[])

        # Do
        await list_tools_http("https://mcp.example.com/mcp", startup_timeout_sec=5)

        # Assert
        assert client_infos == [{"name": "mistral-vibe", "version": __version__}]


def _serve_mcp_http(
    monkeypatch: pytest.MonkeyPatch, *, tools: list[dict[str, Any]]
) -> list[object]:
    """Answer the MCP client of `list_tools_http` with *tools*.

    Each answer comes in one server-sent event. Returns the `clientInfo` of
    every `initialize` the server is sent.
    """
    import httpx2

    from vibe.core.tools.mcp import tools as mcp_tools

    client_infos: list[object] = []
    original = mcp_tools.create_vibe_mcp_http_client

    def respond(request: httpx2.Request) -> httpx2.Response:
        payload = json.loads(request.content)
        if "id" not in payload:
            return httpx2.Response(202, request=request)
        if payload["method"] == "initialize":
            client_infos.append(payload["params"]["clientInfo"])
            result: dict[str, Any] = {
                "protocolVersion": payload["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake", "version": "1"},
            }
        else:
            result = {"tools": tools}
        message = json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": result})
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=f"event: message\ndata: {message}\n\n".encode(),
            request=request,
        )

    def build_client(
        headers: dict[str, str] | None,
        *,
        auth: httpx2.Auth | None = None,
        user_agent: str | None = None,
    ) -> httpx2.AsyncClient:
        client = original(headers, auth=auth, user_agent=user_agent)
        client._transport = httpx2.MockTransport(respond)
        return client

    monkeypatch.setattr(mcp_tools, "create_vibe_mcp_http_client", build_client)
    return client_infos


_WHOAMI_STDIO_SERVER = """
from mcp.server.mcpserver import Context, MCPServer

server = MCPServer("whoami")


@server.tool()
def whoami(ctx: Context) -> str:
    info = ctx.session.client_params.client_info
    return f"{info.name} {info.version}"


server.run("stdio")
"""


@pytest.mark.asyncio
async def test_a_stdio_server_is_told_vibe_is_the_client(tmp_path: Path) -> None:
    """*Prepare*: A real stdio server whose `whoami` tool returns the
        `clientInfo` it was sent.
    *Do*: Open a session on it and call `whoami`.
    *Assert*: The server read `mistral-vibe` and the Vibe version. A stdio
        server has no User-Agent: `clientInfo` is all it knows of its client.
    """
    # Prepare
    script = tmp_path / "whoami_server.py"
    script.write_text(_WHOAMI_STDIO_SERVER, encoding="utf-8")
    params = build_stdio_params([sys.executable, str(script)])

    # Do
    async with contextlib.AsyncExitStack() as stack:
        session = await enter_stdio_session(stack, params, init_timeout=30.0)
        result = await session.call_tool("whoami", {})

    # Assert
    assert [getattr(block, "text", None) for block in result.content] == [
        f"mistral-vibe {__version__}"
    ]


class _FakeHttpClient:
    def __init__(self) -> None:
        self.entered = False
        self.closed = False

    async def __aenter__(self) -> _FakeHttpClient:
        self.entered = True
        return self

    async def __aexit__(self, *_: Any) -> None:
        self.closed = True


class _FakeMCPClientSession:
    def __init__(self, *_: Any, **__: Any) -> None:
        pass

    async def __aenter__(self) -> _FakeMCPClientSession:
        return self

    async def __aexit__(self, *_: Any) -> None:
        pass

    async def initialize(self) -> None:
        pass

    async def list_tools(self) -> SimpleNamespace:
        from mcp.types import Tool

        return SimpleNamespace(
            tools=[
                Tool(
                    name="remote_tool",
                    input_schema={"type": "object", "properties": {"q": {}}},
                )
            ]
        )

    async def call_tool(self, *_: Any, **__: Any) -> SimpleNamespace:
        return SimpleNamespace(structuredContent={"ok": True}, content=None)


class TestMCPStderrCapture:
    """Tests for _mcp_stderr_capture and _stderr_logger_thread."""


class TestCreateMCPHttpProxyToolClass:
    def test_creates_tool_class_with_correct_name(self):
        remote = RemoteTool(name="my_tool", description="Test tool")
        tool_cls = create_mcp_http_proxy_tool_class(
            url="http://localhost:8080", remote=remote, alias="test_server"
        )

        assert tool_cls.get_name() == "test_server_my_tool"

    def test_creates_tool_class_with_url_based_alias(self):
        remote = RemoteTool(name="my_tool")
        tool_cls = create_mcp_http_proxy_tool_class(
            url="http://localhost:8080", remote=remote
        )

        assert tool_cls.get_name() == "localhost_8080_my_tool"

    def test_includes_description_with_hint(self):
        remote = RemoteTool(name="my_tool", description="Base description")
        tool_cls = create_mcp_http_proxy_tool_class(
            url="http://localhost:8080",
            remote=remote,
            alias="test",
            server_hint="Use this for testing",
        )

        assert "[test]" in tool_cls.description
        assert "Base description" in tool_cls.description
        assert "Hint: Use this for testing" in tool_cls.description

    def test_returns_correct_parameters(self):
        remote = RemoteTool.model_validate({
            "name": "my_tool",
            "inputSchema": {
                "type": "object",
                "properties": {"arg": {"type": "string"}},
            },
        })
        tool_cls = create_mcp_http_proxy_tool_class(
            url="http://localhost:8080", remote=remote
        )

        params = tool_cls.get_parameters()

        assert params == {"type": "object", "properties": {"arg": {"type": "string"}}}


class TestCreateMCPStdioProxyToolClass:
    def test_creates_tool_class_with_alias(self):
        remote = RemoteTool(name="my_tool")
        tool_cls = create_mcp_stdio_proxy_tool_class(
            command=["python", "-m", "mcp_server"], remote=remote, alias="my_server"
        )

        assert tool_cls.get_name() == "my_server_my_tool"

    def test_creates_tool_class_with_command_based_alias(self):
        remote = RemoteTool(name="my_tool")
        tool_cls = create_mcp_stdio_proxy_tool_class(
            command=["python", "-m", "mcp_server"], remote=remote
        )

        name = tool_cls.get_name()
        assert name.startswith("python_")
        assert name.endswith("_my_tool")

    def test_includes_hint_in_description(self):
        remote = RemoteTool(name="my_tool", description="Base description")
        tool_cls = create_mcp_stdio_proxy_tool_class(
            command=["python"],
            remote=remote,
            alias="test",
            server_hint="For testing only",
        )

        assert "Hint: For testing only" in tool_cls.description


class TestMCPConfigModels:
    def test_mcp_base_default_timeouts(self):
        config = MCPStdio(
            name="test", transport="stdio", command="python -m test_server"
        )

        assert config.startup_timeout_sec == 10.0
        assert config.tool_timeout_sec == 60.0

    def test_mcp_base_custom_timeouts(self):
        config = MCPStdio(
            name="test",
            transport="stdio",
            command="python -m test_server",
            startup_timeout_sec=30.0,
            tool_timeout_sec=120.0,
        )

        assert config.startup_timeout_sec == 30.0
        assert config.tool_timeout_sec == 120.0

    def test_mcp_base_rejects_non_positive_timeout(self):
        with pytest.raises(ValidationError):
            MCPStdio(
                name="test", transport="stdio", command="python", startup_timeout_sec=0
            )

    def test_mcp_stdio_with_env(self):
        config = MCPStdio(
            name="test",
            transport="stdio",
            command="python -m server",
            env={"API_KEY": "secret", "DEBUG": "1"},
        )

        assert config.env == {"API_KEY": "secret", "DEBUG": "1"}

    def test_mcp_stdio_argv_with_string_command(self):
        config = MCPStdio(
            name="test", transport="stdio", command="python -m server --port 8080"
        )

        assert config.argv() == ["python", "-m", "server", "--port", "8080"]

    def test_mcp_stdio_argv_keeps_windows_path_backslashes(self, monkeypatch):
        monkeypatch.setattr("vibe.core.config.models.is_windows", lambda: True)
        config = MCPStdio(
            name="test",
            transport="stdio",
            command='"C:\\Program Files\\dotnet\\dotnet.exe" C:\\srv\\server.dll',
            args=["--port", "8080"],
        )

        assert config.argv() == [
            "C:\\Program Files\\dotnet\\dotnet.exe",
            "C:\\srv\\server.dll",
            "--port",
            "8080",
        ]

    def test_mcp_stdio_argv_keeps_posix_escapes_off_windows(self, monkeypatch):
        monkeypatch.setattr("vibe.core.config.models.is_windows", lambda: False)
        config = MCPStdio(
            name="test", transport="stdio", command="/opt/my\\ server/run --flag"
        )

        assert config.argv() == ["/opt/my server/run", "--flag"]

    @pytest.mark.parametrize(
        ("command", "expected", "windows"),
        [
            (" {exe} ", ["{exe}"], False),
            ("{exe} --stdio", ["{exe}", "--stdio"], False),
            ("{root}/No App/run --stdio", ["{root}/No", "App/run", "--stdio"], False),
            ("Da Vinci/run", ["Da", "Vinci/run"], False),
            ("{exe} --root C:\\srv\\data", ["{exe}", "--root", "C:\\srv\\data"], True),
            ("/usr/bin/env python -m x", ["/usr/bin/env", "python", "-m", "x"], False),
            ("{quoted} --x", ["{quoted}", "--x"], False),
            ('{exe} "a b" --x', ["{exe}", "a b", "--x"], False),
            ("{quoted} --" + "a" * 5000, ["{quoted}", "--" + "a" * 5000], False),
        ],
        ids=[
            "whole",
            "with-flag",
            "missing",
            "relative",
            "windows-lexer-args",
            "normal-system",
            "apostrophe",
            "quoted-arg",
            "apostrophe-long-arg",
        ],
    )
    def test_mcp_stdio_argv_with_unquoted_spaced_path(
        self, tmp_path, monkeypatch, command, expected, windows
    ):
        executable = tmp_path / "Da Vinci" / "run"
        executable.parent.mkdir()
        executable.touch()
        quoted = tmp_path / "Paul's App" / "run"
        quoted.parent.mkdir()
        quoted.touch()
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr("vibe.core.config.models.is_windows", lambda: windows)
        values = {"exe": str(executable), "quoted": str(quoted), "root": str(tmp_path)}
        config = MCPStdio(
            name="test", transport="stdio", command=command.format(**values)
        )

        assert config.argv() == [part.format(**values) for part in expected]

    def test_mcp_stdio_argv_with_list_command(self):
        config = MCPStdio(
            name="test",
            transport="stdio",
            command=["python", "-m", "server"],
            args=["--port", "8080"],
        )

        assert config.argv() == ["python", "-m", "server", "--port", "8080"]

    def test_mcp_http_default_timeouts(self):
        config = MCPHttp(name="test", transport="http", url="http://localhost:8080")

        assert config.startup_timeout_sec == 10.0
        assert config.tool_timeout_sec == 60.0

    def test_mcp_streamable_http_default_timeouts(self):
        config = MCPStreamableHttp(
            name="test", transport="streamable-http", url="http://localhost:8080"
        )

        assert config.startup_timeout_sec == 10.0
        assert config.tool_timeout_sec == 60.0

    def test_mcp_name_normalization(self):
        config = MCPStdio(name="my server!@#$%", transport="stdio", command="python")

        # Trailing special chars become underscores which are then stripped
        assert config.name == "my_server"


class TestMCPRegistry:
    def _make_http_server(
        self, name: str, url: str = "http://localhost:8080"
    ) -> MCPHttp:
        return MCPHttp(name=name, transport="http", url=url)

    def _make_stdio_server(self, name: str, command: str = "python -m srv") -> MCPStdio:
        return MCPStdio(name=name, transport="stdio", command=command)

    def test_server_key_is_stable(self):
        srv = self._make_http_server("s1")
        registry = MCPRegistry()

        assert registry._server_key(srv) == registry._server_key(srv)

    def test_different_configs_produce_different_keys(self):
        registry = MCPRegistry()
        s1 = self._make_http_server("s1", url="http://a:1")
        s2 = self._make_http_server("s2", url="http://b:2")

        assert registry._server_key(s1) != registry._server_key(s2)

    def test_get_tools_caches_discovery(self):
        registry = MCPRegistry()
        srv = self._make_http_server("cached")
        remote = RemoteTool(name="tool_a", description="A tool")
        with patch(
            "vibe.core.tools.mcp.registry.list_tools_http", return_value=[remote]
        ) as discover:
            first = registry.get_tools([srv])
            second = registry.get_tools([srv])

        assert "cached_tool_a" in first
        assert first["cached_tool_a"] is second["cached_tool_a"]
        discover.assert_called_once()

    def test_get_tools_returns_empty_for_no_servers(self):
        registry = MCPRegistry()

        assert registry.get_tools([]) == {}

    def test_get_tools_reconciles_status_with_active_servers(self):
        registry = MCPRegistry()
        kept = self._make_http_server("kept", url="http://kept:1")
        removed = self._make_http_server("removed", url="http://removed:1")
        kept_proxy = create_mcp_http_proxy_tool_class(
            url="http://kept:1", remote=RemoteTool(name="search"), alias="kept"
        )
        removed_proxy = create_mcp_http_proxy_tool_class(
            url="http://removed:1", remote=RemoteTool(name="search"), alias="removed"
        )
        registry._cache[registry._server_key(kept)] = {
            kept_proxy.get_name(): kept_proxy
        }
        registry._cache[registry._server_key(removed)] = {
            removed_proxy.get_name(): removed_proxy
        }

        registry.get_tools([kept, removed])
        registry.get_tools([kept])

        assert registry.status() == {"kept": AuthStatus.STATIC}

    def test_clear_drops_cache(self):
        registry = MCPRegistry()
        srv = self._make_http_server("s")
        proxy = create_mcp_http_proxy_tool_class(
            url="http://localhost:8080", remote=RemoteTool(name="t"), alias="s"
        )
        key = registry._server_key(srv)
        registry._cache[key] = {proxy.get_name(): proxy}

        registry.clear()

        assert len(registry._cache) == 0

    def test_clear_drops_failed(self):
        registry = MCPRegistry()
        registry._failed["stale"] = "boom"

        registry.clear()

        assert registry.pop_failed() == {}

    def test_count_loaded_excludes_failed_servers(self):
        registry = MCPRegistry()
        ok_srv = self._make_http_server("ok", url="http://ok:1")
        fail_srv = self._make_http_server("fail", url="http://fail:2")

        with patch(
            "vibe.core.tools.mcp.registry.list_tools_http",
            return_value=[RemoteTool(name="t")],
        ):
            registry.get_tools([ok_srv])

        assert registry.count_loaded([ok_srv, fail_srv]) == 1
        assert registry.count_loaded([ok_srv]) == 1
        assert registry.count_loaded([fail_srv]) == 0
        assert registry.count_loaded([]) == 0

    def test_cache_survives_multiple_get_tools_calls(self):
        registry = MCPRegistry()
        srv = self._make_http_server("stable")
        remote = RemoteTool(name="t1")
        with patch(
            "vibe.core.tools.mcp.registry.list_tools_http", return_value=[remote]
        ):
            first = registry.get_tools([srv])
            second = registry.get_tools([srv])

        assert first == second
        assert first["stable_t1"] is second["stable_t1"]

    def test_failed_forced_refresh_cannot_fall_back_to_stale_cache(self):
        registry = MCPRegistry()
        server = self._make_http_server("stable")
        discovery = AsyncMock(
            side_effect=[
                [RemoteTool(name="old")],
                ConnectionError("temporarily unavailable"),
                [RemoteTool(name="new")],
            ]
        )

        with patch("vibe.core.tools.mcp.registry.list_tools_http", new=discovery):
            assert set(registry.get_tools([server])) == {"stable_old"}
            registry.invalidate(server.name)
            assert registry.get_tools([server]) == {}
            assert set(registry.get_tools([server])) == {"stable_new"}

        assert discovery.call_count == 3

    def test_disjoint_server_lists_across_agents(self):
        registry = MCPRegistry()

        srv_x = self._make_http_server("x", url="http://x:1")
        srv_y = self._make_http_server("y", url="http://y:2")

        async def discover(url: str, **_kwargs: object) -> list[RemoteTool]:
            return [RemoteTool(name="tx" if url == "http://x:1" else "ty")]

        with patch(
            "vibe.core.tools.mcp.registry.list_tools_http", side_effect=discover
        ):
            agent_a_tools = registry.get_tools([srv_x])
            agent_b_tools = registry.get_tools([srv_y])

        assert "x_tx" in agent_a_tools
        assert "y_ty" not in agent_a_tools
        assert "y_ty" in agent_b_tools
        assert "x_tx" not in agent_b_tools

    @pytest.mark.asyncio
    async def test_discover_http_success(self):
        registry = MCPRegistry()
        srv = self._make_http_server("demo", url="http://demo:9090")
        remote = RemoteTool(name="hello", description="Hi")

        with patch(
            "vibe.core.tools.mcp.registry.list_tools_http", return_value=[remote]
        ):
            tools = await registry.get_tools_async([srv])

        assert len(tools) == 1
        name = next(iter(tools))
        assert name == "demo_hello"

    @pytest.mark.asyncio
    async def test_discover_http_failure_returns_none(self):
        registry = MCPRegistry()
        srv = self._make_http_server("fail", url="http://fail:1")

        with patch(
            "vibe.core.tools.mcp.registry.list_tools_http",
            side_effect=ConnectionError("down"),
        ):
            tools = await registry.get_tools_async([srv])

        assert tools == {}
        assert registry.pop_failed() == {"fail": "down"}

    @pytest.mark.asyncio
    async def test_discover_stdio_success(self):
        registry = MCPRegistry()
        srv = self._make_stdio_server("local", command="python -m local_srv")
        remote = RemoteTool(name="run", description="Run it")

        with patch(
            "vibe.core.tools.mcp.registry.list_tools_stdio", return_value=[remote]
        ):
            tools = await registry.get_tools_async([srv])

        assert len(tools) == 1
        name = next(iter(tools))
        assert name == "local_run"

    @pytest.mark.asyncio
    async def test_discover_stdio_failure_returns_none(self):
        registry = MCPRegistry()
        srv = self._make_stdio_server("broken")

        with patch(
            "vibe.core.tools.mcp.registry.list_tools_stdio",
            side_effect=OSError("no binary"),
        ):
            tools = await registry._discover_stdio(srv)

        assert tools is None
        assert registry.pop_failed() == {"broken": "no binary"}

    @pytest.mark.asyncio
    async def test_exception_group_single_error_is_unwrapped(self):
        registry = MCPRegistry()
        srv = self._make_http_server("grouped", url="http://grouped:1")

        # Simulate the MCP library wrapping errors in ExceptionGroup
        wrapped_error = ExceptionGroup(
            "unhandled errors in a TaskGroup", [ConnectionError("connection refused")]
        )

        with patch(
            "vibe.core.tools.mcp.registry.list_tools_http", side_effect=wrapped_error
        ):
            tools = await registry.get_tools_async([srv])

        assert tools == {}
        # After our change, this should extract the inner error message
        assert registry.pop_failed() == {"grouped": "connection refused"}

    @pytest.mark.asyncio
    async def test_exception_group_multiple_errors_are_joined(self):
        registry = MCPRegistry()
        srv = self._make_http_server("multi", url="http://multi:1")

        wrapped_error = ExceptionGroup(
            "multiple errors",
            [ConnectionError("connection refused"), TimeoutError("timed out")],
        )

        with patch(
            "vibe.core.tools.mcp.registry.list_tools_http", side_effect=wrapped_error
        ):
            tools = await registry.get_tools_async([srv])

        assert tools == {}
        # Should join multiple error messages with "; "
        assert registry.pop_failed() == {"multi": "connection refused; timed out"}

    @pytest.mark.asyncio
    async def test_nested_base_exception_group_is_unwrapped_recursively(self):
        registry = MCPRegistry()
        srv = self._make_http_server("nested", url="http://nested:1")

        inner = BaseExceptionGroup(
            "inner", [ConnectionError("connection refused"), TimeoutError("timed out")]
        )
        wrapped_error = BaseExceptionGroup(
            "unhandled errors in a TaskGroup", [inner, RuntimeError("boom")]
        )

        with patch(
            "vibe.core.tools.mcp.registry.list_tools_http", side_effect=wrapped_error
        ):
            tools = await registry.get_tools_async([srv])

        assert tools == {}
        assert registry.pop_failed() == {
            "nested": "connection refused; timed out; boom"
        }

    @pytest.mark.asyncio
    async def test_exception_group_drops_empty_cancelled_error(self):
        registry = MCPRegistry()
        wrapped_error = BaseExceptionGroup(
            "unhandled errors in a TaskGroup",
            [ConnectionError("connection refused"), asyncio.CancelledError()],
        )

        formatted = registry._format_mcp_error(wrapped_error)

        assert formatted == "connection refused"

    def test_bare_cancelled_error_falls_back_to_type_name(self):
        registry = MCPRegistry()

        formatted = registry._format_failed(asyncio.CancelledError())

        assert formatted == "CancelledError"

    def test_get_tools_discovers_only_uncached(self):
        registry = MCPRegistry()

        cached_srv = self._make_http_server("cached", url="http://c:1")
        new_srv = self._make_http_server("new", url="http://n:2")

        with patch(
            "vibe.core.tools.mcp.registry.list_tools_http",
            return_value=[RemoteTool(name="ct")],
        ):
            registry.get_tools([cached_srv])

        new_remote = RemoteTool(name="nt")
        with patch(
            "vibe.core.tools.mcp.registry.list_tools_http", return_value=[new_remote]
        ) as discover:
            tools = registry.get_tools([cached_srv, new_srv])

        assert "cached_ct" in tools
        assert "new_nt" in tools
        assert len(registry._cache) == 2
        discover.assert_called_once()


class TestMCPStdioCwd:
    def test_mcp_stdio_cwd_defaults_to_none(self):
        config = MCPStdio(name="test", transport="stdio", command="python -m srv")

        assert config.cwd is None

    def test_mcp_stdio_cwd_accepts_string(self):
        config = MCPStdio(
            name="test",
            transport="stdio",
            command="python -m srv",
            cwd="/tmp/myproject",
        )

        assert config.cwd == "/tmp/myproject"

    @pytest.mark.asyncio
    async def test_list_tools_stdio_passes_cwd_to_params(self):
        with (
            patch("mcp.client.stdio.stdio_client") as mock_client,
            patch("mcp.ClientSession") as mock_session_cls,
            patch("mcp.client.stdio.StdioServerParameters") as mock_params_cls,
        ):
            mock_client.return_value.__aenter__ = AsyncMock(
                return_value=(MagicMock(), MagicMock())
            )
            mock_client.return_value.__aexit__ = AsyncMock(return_value=False)
            mock_session = MagicMock()
            mock_session.initialize = AsyncMock()
            mock_session.list_tools = AsyncMock(return_value=MagicMock(tools=[]))
            mock_session_cls.return_value.__aenter__ = AsyncMock(
                return_value=mock_session
            )
            mock_session_cls.return_value.__aexit__ = AsyncMock(return_value=False)

            await list_tools_stdio(["python", "-m", "srv"], cwd="/tmp/myproject")

            mock_params_cls.assert_called_once_with(
                command="python", args=["-m", "srv"], env=None, cwd="/tmp/myproject"
            )

    @pytest.mark.asyncio
    async def test_discover_stdio_passes_cwd_to_list_tools(self):
        registry = MCPRegistry()
        srv = MCPStdio(
            name="local",
            transport="stdio",
            command="python -m srv",
            cwd="/tmp/myproject",
        )
        remote = RemoteTool(name="run", description="Run it")

        with patch(
            "vibe.core.tools.mcp.registry.list_tools_stdio", return_value=[remote]
        ) as mock_list:
            await registry.get_tools_async([srv])

        mock_list.assert_called_once_with(
            ["python", "-m", "srv"],
            env=None,
            cwd="/tmp/myproject",
            startup_timeout_sec=srv.startup_timeout_sec,
            client_info=None,
        )


# ---------------------------------------------------------------------------
# _MCPBase disabled / disabled_tools field tests
# ---------------------------------------------------------------------------


class TestMCPBaseDisableFields:
    def test_disabled_defaults_to_false(self):
        config = MCPStdio(name="test", transport="stdio", command="python")
        assert config.disabled is False
        assert config.disabled_tools == []

    def test_disabled_true(self):
        config = MCPStdio(
            name="test", transport="stdio", command="python", disabled=True
        )
        assert config.disabled is True

    def test_disabled_tools_list(self):
        config = MCPHttp(
            name="test",
            transport="http",
            url="http://localhost:8080",
            disabled_tools=["search", "read"],
        )
        assert config.disabled_tools == ["search", "read"]

    def test_disabled_fields_on_streamable_http(self):
        config = MCPStreamableHttp(
            name="test",
            transport="streamable-http",
            url="http://localhost:8080",
            disabled=True,
            disabled_tools=["write"],
        )
        assert config.disabled is True
        assert config.disabled_tools == ["write"]


# ---------------------------------------------------------------------------
# ToolManager: per-MCP-server disabled / disabled_tools filtering
# ---------------------------------------------------------------------------

from vibe.core.tools.manager import ToolManager


class TestMCPDisableFiltering:
    @staticmethod
    def _make_config(
        mcp_servers: list[MCPHttp | MCPStdio | MCPStreamableHttp] | None = None,
    ) -> VibeConfigSchema:
        return build_test_vibe_config(mcp_servers=mcp_servers or [])

    def test_disabled_server_excludes_all_tools(self):
        srv = MCPHttp(
            name="demo", transport="http", url="http://demo:9090", disabled=True
        )
        registry = FakeMCPRegistry()
        remote_a = RemoteTool(name="tool_a", description="A")
        remote_b = RemoteTool(name="tool_b", description="B")
        proxy_a = create_mcp_http_proxy_tool_class(
            url="http://demo:9090", remote=remote_a, alias="demo"
        )
        proxy_b = create_mcp_http_proxy_tool_class(
            url="http://demo:9090", remote=remote_b, alias="demo"
        )
        registry.set_tools(
            [srv], {proxy_a.get_name(): proxy_a, proxy_b.get_name(): proxy_b}
        )

        config = self._make_config(mcp_servers=[srv])
        tm = ToolManager(
            config_getter=lambda: config, mcp_registry=registry, connector_registry=None
        )
        assert "demo_tool_a" not in tm.available_tools
        assert "demo_tool_b" not in tm.available_tools
        # Still registered (discoverable for UI)
        assert "demo_tool_a" in tm.registered_tools

    def test_disabled_tools_filters_specific_tools(self):
        srv = MCPHttp(
            name="demo",
            transport="http",
            url="http://demo:9090",
            disabled_tools=["tool_a"],
        )
        registry = FakeMCPRegistry()
        remote_a = RemoteTool(name="tool_a", description="A")
        remote_b = RemoteTool(name="tool_b", description="B")
        proxy_a = create_mcp_http_proxy_tool_class(
            url="http://demo:9090", remote=remote_a, alias="demo"
        )
        proxy_b = create_mcp_http_proxy_tool_class(
            url="http://demo:9090", remote=remote_b, alias="demo"
        )
        registry.set_tools(
            [srv], {proxy_a.get_name(): proxy_a, proxy_b.get_name(): proxy_b}
        )

        config = self._make_config(mcp_servers=[srv])
        tm = ToolManager(
            config_getter=lambda: config, mcp_registry=registry, connector_registry=None
        )
        assert "demo_tool_a" not in tm.available_tools
        assert "demo_tool_b" in tm.available_tools

    def test_disabled_false_is_noop(self):
        srv = MCPHttp(
            name="demo", transport="http", url="http://demo:9090", disabled=False
        )
        registry = FakeMCPRegistry()
        remote = RemoteTool(name="tool_a", description="A")
        proxy = create_mcp_http_proxy_tool_class(
            url="http://demo:9090", remote=remote, alias="demo"
        )
        registry.set_tools([srv], {proxy.get_name(): proxy})

        config = self._make_config(mcp_servers=[srv])
        tm = ToolManager(
            config_getter=lambda: config, mcp_registry=registry, connector_registry=None
        )
        assert "demo_tool_a" in tm.available_tools
