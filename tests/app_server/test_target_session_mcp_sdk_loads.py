"""When a target Session loads the MCP SDK and the server stack it imports.

Any ``mcp`` import (mcp>=2.3) loads ``mcp.server``, which imports
``starlette``, ``sse_starlette`` and ``uvicorn``: startup time, and objects
outside the heap the app server freezes before it serves.
``vibe.app_server._target_preload``'s docstring names where a target Session
may load them: the first listing of an MCP server's tools (HTTP or stdio), or
its first MCP tool call. These tests fail when one of the four loads earlier,
or on a path that does not load it today.

Each test runs a private stdio app server (``vibe-app-server`` without
``--shared``) in its own process, with the target runtime preloaded, drives
real target Sessions over its JSON-RPC protocol, and reads which of the four
packages the process had loaded when it wrote each message. The CLI runs this
private server. Vibe Desktop runs it with ``--multiplex``: its Sessions open
through the same code, but these tests do not drive the multiplexed transport.
The shared app server (``--shared``) is left out on purpose:
``vibe/app_server/_eager_imports.py`` imports ``mcp`` there shortly after it
starts serving, whatever its Sessions do.

Not covered: a client that sends ``initialize.environment``. It gets a local
Session, never a target one (``_new_session_host`` declines the target runtime
for it, and ``_require_runtime_for_environment`` refuses to resume one), so
these tests cannot open a target Session for it. Only the CLI's connection to
the shared server sends it. Once that server opens target Sessions
(HAR-1926), such an open imports ``mcp.client.stdio`` through
``mcp_stdio_defaults`` (``vibe/core/tools/mcp/stdio_defaults.py``), which costs
nothing there: that server imports ``mcp`` eagerly.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import queue
import signal
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

from tests.offline import offline_environment
from tests.stubs.mistral_responses import mistral_completion, mistral_sse_payload

_SDK_PACKAGES = ("mcp", "sse_starlette", "starlette", "uvicorn")
_STDIO_MCP_SERVER = (
    Path(__file__).resolve().parents[1] / "stubs" / "fake_mcp_stdio_server.py"
)
# The app server's side of Session open, whichever host lists MCP tools: an
# import under one of these runs while ``session/start`` is handled, not in
# the listing it starts.
_SESSION_OPEN_FUNCTIONS = (
    ("vibe.app_server.server", "_open_initial_session"),
    ("vibe.app_server._target_session_store", "_open_locked"),
)


def _session_open_frames() -> tuple[tuple[str, str], ...]:
    frames: list[tuple[str, str]] = []
    for module, function in _SESSION_OPEN_FUNCTIONS:
        spec = importlib.util.find_spec(module)
        assert spec is not None and spec.origin is not None, module
        source = Path(spec.origin).read_text(encoding="utf-8")
        assert f"def {function}(" in source, f"{module}.{function} no longer exists"
        frames.append((Path(spec.origin).name, function))
    return tuple(frames)


# argv: PROBE FIRST_IMPORTS. Runs ``vibe-app-server``'s entry point without
# ``--shared``. Before each line it writes to stdout, it appends to PROBE which
# of the packages are loaded; FIRST_IMPORTS gets the stack of the first import
# of each.
_SERVE_AND_PROBE = f"""
import json, sys, threading, traceback

PACKAGES = {_SDK_PACKAGES!r}
probe = open(sys.argv[1], "a", encoding="utf-8")
first_imports = open(sys.argv[2], "a", encoding="utf-8")
lock = threading.Lock()


class RecordFirstImport:
    def find_spec(self, name, path=None, target=None):
        if name in PACKAGES and name not in sys.modules:
            with lock:
                stack = traceback.extract_stack()[:-1]
                first_imports.write(json.dumps({{
                    "package": name,
                    "frames": [[frame.filename, frame.name] for frame in stack],
                    "stack": traceback.format_list(stack),
                }}) + "\\n")
                first_imports.flush()
        return None


sys.meta_path.insert(0, RecordFirstImport())


class ProbedStdout:
    def __init__(self, stream):
        self._stream = stream

    def write(self, data):
        record = json.dumps({{
            "loaded": [name for name in PACKAGES if name in sys.modules],
            "target_runtime": "mistralai.vibe.harness.runtime" in sys.modules,
        }})
        with lock:
            probe.write((record + "\\n") * data.count(b"\\n"))
            probe.flush()
        return self._stream.write(data)

    def flush(self):
        self._stream.flush()


from vibe.app_server.transport import StdioJsonRpcTransport

StdioJsonRpcTransport.from_standard_streams = classmethod(
    lambda cls: cls(sys.stdin.buffer, ProbedStdout(sys.stdout.buffer))
)

from vibe.app_server.stdio import main

main([])
"""

_CONNECTOR = {
    "id": "fake-connector-id",
    "name": "fake_issues",
    "display_name": "Fake issues",
    "status": {"is_ready": True},
    "tools": [
        {
            "name": "search",
            "description": "Search issues.",
            "inputSchema": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
            },
        }
    ],
}
_HTTP_MCP_TOOL = {
    "name": "echo",
    "description": "Echo a value.",
    "inputSchema": {
        "type": "object",
        "properties": {"value": {"type": "string"}},
        "required": ["value"],
    },
}


@dataclass
class _FakeBackend:
    """Everything the app server reaches, on one localhost port: an
    OpenAI-compatible model, the connectors bootstrap and gateway, and a
    streamable-HTTP MCP server at ``/mcp``.

    The model answers a turn's first request by running ``code`` through
    ``run_typescript`` when it is set, and any other request with text.
    """

    connectors: list[dict[str, Any]] = field(default_factory=list)
    code: str | None = None
    tool_results: list[str] = field(default_factory=list)
    gateway_calls: list[dict[str, Any]] = field(default_factory=list)
    http_mcp_methods: list[str] = field(default_factory=list)
    port: int = 0
    _server: ThreadingHTTPServer | None = None

    def start(self) -> None:
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._server.daemon_threads = True
        self.port = int(self._server.server_address[1])
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        backend = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                path = self.path.partition("?")[0]
                if path == "/v1/models":
                    self._json({
                        "object": "list",
                        "data": [{"id": "fake-model", "max_context_length": 128000}],
                    })
                elif path == "/v1/connectors/bootstrap":
                    self._json({"connectors": backend.connectors})
                elif path == "/v1/users/me":
                    self._json({}, status=401)
                elif path == "/mcp":
                    self._json({}, status=405)
                else:
                    self._json({}, status=404)

            def do_DELETE(self) -> None:
                self._json({})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                path = self.path.partition("?")[0]
                if path == "/v1/chat/completions":
                    self._chat(body)
                elif path.startswith("/v1/connectors-gateway/"):
                    backend.gateway_calls.append({"path": path, "body": body})
                    arguments = (body.get("params") or {}).get("arguments") or {}
                    self._json({
                        "jsonrpc": "2.0",
                        "id": body.get("id"),
                        "result": {
                            "content": [
                                {
                                    "type": "text",
                                    "text": f"issue for {arguments.get('query')}",
                                }
                            ],
                            "isError": False,
                        },
                    })
                elif path == "/mcp":
                    self._mcp(body)
                else:
                    self._json({}, status=404)

            def _mcp(self, body: dict[str, Any]) -> None:
                method = body.get("method", "")
                backend.http_mcp_methods.append(method)
                if "id" not in body:
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                params = body.get("params") or {}
                result: dict[str, Any] = {}
                if method == "initialize":
                    result = {
                        "protocolVersion": params.get("protocolVersion"),
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "fake-http-mcp", "version": "1.0.0"},
                    }
                elif method == "tools/list":
                    result = {"tools": [_HTTP_MCP_TOOL]}
                elif method == "tools/call":
                    value = (params.get("arguments") or {}).get("value", "")
                    result = {
                        "content": [{"type": "text", "text": str(value)}],
                        "isError": False,
                    }
                self._json({"jsonrpc": "2.0", "id": body["id"], "result": result})

            def _chat(self, body: dict[str, Any]) -> None:
                messages = body.get("messages") or []
                last_user = max(
                    (i for i, m in enumerate(messages) if m.get("role") == "user"),
                    default=-1,
                )
                results = [
                    str(m.get("content"))
                    for m in messages[last_user + 1 :]
                    if m.get("role") == "tool"
                ]
                content = "done"
                tool_calls: list[dict[str, Any]] | None = None
                if backend.code is not None and not results:
                    content = ""
                    tool_calls = [
                        {
                            "index": 0,
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "run_typescript",
                                "arguments": json.dumps({"code": backend.code}),
                            },
                        }
                    ]
                else:
                    backend.tool_results.extend(results)
                if not body.get("stream"):
                    self._json(mistral_completion(content, tool_calls=tool_calls))
                    return
                self._send(
                    mistral_sse_payload(content, tool_calls), "text/event-stream"
                )

            def _json(self, payload: dict[str, Any], status: int = 200) -> None:
                self._send(json.dumps(payload).encode(), "application/json", status)

            def _send(self, data: bytes, content_type: str, status: int = 200) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        return Handler


@dataclass(frozen=True)
class _Loaded:
    """What the app server process had loaded when it wrote one message."""

    packages: list[str]
    target_runtime: bool


class _AppServer:
    """A private stdio app server in its own process, driven over stdio."""

    def __init__(self, home: Path, workspace: Path, env: dict[str, str]) -> None:
        self._probe = home / "probe.jsonl"
        self._first_imports = home / "first-imports.jsonl"
        self._stderr_path = home / "stderr.log"
        self._workspace = workspace
        with self._stderr_path.open("wb") as stderr:
            self._process = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    _SERVE_AND_PROBE,
                    str(self._probe),
                    str(self._first_imports),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr,
                env=env,
                cwd=workspace,
                start_new_session=True,
            )
        self._messages: queue.Queue[tuple[int, dict[str, Any]]] = queue.Queue()
        self._last_id = 0
        self._lines_read = 0
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        assert self._process.stdout is not None
        for index, line in enumerate(self._process.stdout):
            self._lines_read = index + 1
            self._messages.put((index, json.loads(line)))

    def _send(self, message: dict[str, Any]) -> None:
        assert self._process.stdin is not None
        self._process.stdin.write((json.dumps(message) + "\n").encode())
        self._process.stdin.flush()

    def _receive(self, deadline: float) -> tuple[int, dict[str, Any]]:
        try:
            return self._messages.get(timeout=max(0.0, deadline - time.monotonic()))
        except queue.Empty:
            raise AssertionError(
                f"no message from the app server in time\n{self.stderr()}"
            ) from None

    def _loaded_at(self, index: int) -> _Loaded:
        record = json.loads(self._probe.read_text(encoding="utf-8").splitlines()[index])
        return _Loaded(record["loaded"], record["target_runtime"])

    def request(
        self, method: str, params: dict[str, Any], timeout: float = 60
    ) -> tuple[dict[str, Any], _Loaded]:
        """The result, and what was loaded when the server wrote it."""
        self._last_id += 1
        request_id = self._last_id
        self._send({
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params,
        })
        deadline = time.monotonic() + timeout
        while True:
            index, message = self._receive(deadline)
            if message.get("id") == request_id and "method" not in message:
                assert "error" not in message, (method, message["error"])
                return message["result"], self._loaded_at(index)
            self._refuse(message)

    def notification(
        self, method: str, timeout: float = 60
    ) -> tuple[dict[str, Any], _Loaded]:
        deadline = time.monotonic() + timeout
        while True:
            index, message = self._receive(deadline)
            if message.get("method") == method and "id" not in message:
                return message["params"], self._loaded_at(index)
            self._refuse(message)

    def _refuse(self, message: dict[str, Any]) -> None:
        if "method" not in message or "id" not in message:
            return
        self._send({
            "jsonrpc": "2.0",
            "id": message["id"],
            "error": {"code": -32601, "message": f"not handled: {message['method']}"},
        })

    def initialize(self) -> _Loaded:
        _, loaded = self.request(
            "initialize",
            {
                "clientInfo": {"name": "test", "version": "1"},
                "capabilities": {"callbackKinds": ["approval"]},
            },
        )
        self._send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        return loaded

    def open_session(self) -> tuple[str, _Loaded]:
        result, loaded = self.request(
            "session/start",
            {"agentConfig": {"cwd": str(self._workspace), "autoApprove": True}},
        )
        return result["state"]["session"]["id"], loaded

    def run_turn(self, session_id: str, text: str) -> _Loaded:
        self.request(
            "turn/start",
            {"sessionId": session_id, "message": [{"type": "text", "text": text}]},
        )
        completed, loaded = self.notification("turn/completed")
        assert completed["turn"]["status"] == "completed", completed
        return loaded

    def poll(
        self,
        method: str,
        params: dict[str, Any],
        done: Callable[[dict[str, Any]], bool],
        timeout: float = 30,
    ) -> tuple[dict[str, Any], _Loaded]:
        deadline = time.monotonic() + timeout
        while True:
            result, loaded = self.request(method, params)
            if done(result):
                return result, loaded
            assert time.monotonic() < deadline, (method, result)
            time.sleep(0.1)

    def _first_import_records(self) -> list[dict[str, Any]]:
        if not self._first_imports.exists():
            return []
        return [
            json.loads(line) for line in self._first_imports.read_text().splitlines()
        ]

    def first_imports(self) -> str:
        records = self._first_import_records()
        if not records:
            return "none of the packages was imported"
        return "\n".join(
            f"first import of {record['package']}:\n" + "".join(record["stack"])
            for record in records
        )

    def first_imports_inside(self, frames: tuple[tuple[str, str], ...]) -> list[str]:
        """The packages first imported under one of ``frames`` (file name,
        function) on the stack.
        """
        return [
            record["package"]
            for record in self._first_import_records()
            if any(
                (Path(filename).name, function) in frames
                for filename, function in record["frames"]
            )
        ]

    def stderr(self) -> str:
        return self._stderr_path.read_text(errors="replace")[-4000:]

    def stop(self) -> None:
        if self._process.stdin is not None:
            self._process.stdin.close()
        try:
            self._process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            if sys.platform == "win32":
                self._process.kill()
            else:
                os.killpg(self._process.pid, signal.SIGKILL)
            self._process.wait(timeout=10)
            return
        self._reader.join(timeout=10)
        probed = (
            len(self._probe.read_text(encoding="utf-8").splitlines())
            if self._probe.exists()
            else 0
        )
        # A line that bypassed the probe would pair every later message with
        # an earlier record.
        assert probed == self._lines_read, (
            f"{probed} probe records for {self._lines_read} lines on stdout"
        )


@pytest.fixture
def backend() -> Iterator[_FakeBackend]:
    fake = _FakeBackend()
    fake.start()
    try:
        yield fake
    finally:
        fake.close()


def _start_app_server(
    tmp_path: Path, port: int, *, connectors: bool = False, extra: str = ""
) -> _AppServer:
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    (home / ".vibe").mkdir(parents=True)
    workspace.mkdir()
    (home / ".vibe" / "config.toml").write_text(
        'active_model = "test-model"\n'
        "enable_telemetry = false\n"
        "enable_otel = false\n"
        "enable_model_catalog = false\n"
        f"enable_connectors = {str(connectors).lower()}\n"
        "include_project_context = false\n"
        "auto_worktree = false\n"
        "\n[experiments]\nenable = false\n"
        "\n[session_logging]\ngenerate_titles = false\n"
        "\n[[providers]]\n"
        'name = "mistral"\n'
        f'api_base = "http://127.0.0.1:{port}/v1"\n'
        'api_key_env_var = "MISTRAL_API_KEY"\n'
        'backend = "mistral"\n'
        "\n[[models]]\n"
        'name = "fake-model"\n'
        'provider = "mistral"\n'
        'alias = "test-model"\n'
        "max_context_length = 128000\n" + extra,
        encoding="utf-8",
    )
    env = {
        **offline_environment(os.environ),
        "HOME": str(home),
        "USERPROFILE": str(home),
        "VIBE_HOME": str(home / ".vibe"),
        "VIBE_TEST_DISABLE_KEYRING": "1",
        "VIBE_TEST_DISABLE_AUTO_TITLE": "1",
        "VIBE_DISABLE_EXTERNAL_MONITORING": "1",
        # Opens target Sessions, and makes the process preload the runtime.
        "VIBE_EXPERIMENTAL_TARGET_RUNTIME": "true",
        "MISTRAL_API_KEY": "test-key",
    }
    return _AppServer(home, workspace, env)


@pytest.mark.timeout(120)
def test_opening_a_target_session_and_its_first_turn_load_none_of_the_mcp_sdk(
    tmp_path: Path, backend: _FakeBackend
) -> None:
    server = _start_app_server(tmp_path, backend.port)
    try:
        initialized = server.initialize()
        session_id, opened = server.open_session()
        after_turn = server.run_turn(session_id, "hello")
    finally:
        server.stop()

    assert initialized.target_runtime, "the target runtime was not preloaded"
    assert initialized.packages == [], server.first_imports()
    assert opened.packages == [], server.first_imports()
    assert after_turn.packages == [], server.first_imports()


@pytest.mark.timeout(120)
def test_stdio_and_http_mcp_servers_load_none_of_the_mcp_sdk_before_their_listing(
    tmp_path: Path, backend: _FakeBackend
) -> None:
    stdio_lists = tmp_path / "stdio-lists.log"
    server = _start_app_server(
        tmp_path,
        backend.port,
        extra=(
            "\n[[mcp_servers]]\n"
            'name = "fake_stdio"\n'
            'transport = "stdio"\n'
            f"command = {json.dumps(sys.executable)}\n"
            f"args = {json.dumps([str(_STDIO_MCP_SERVER), str(stdio_lists)])}\n"
            "\n[[mcp_servers]]\n"
            'name = "fake_http"\n'
            'transport = "streamable-http"\n'
            f'url = "http://127.0.0.1:{backend.port}/mcp"\n'
        ),
    )
    backend.code = (
        "async function main() { return ["
        "await tools.mcp_fake_stdio.echo({value: 'from-stdio'}), "
        "await tools.mcp_fake_http.echo({value: 'from-http'})]; }"
    )
    try:
        # Opening the Session starts listing its MCP servers' tools in the
        # background, so the listing may finish before ``session/start``
        # answers. The latest message before it is ``initialize``'s answer;
        # past it, the first-import stacks tell Session open from the listing.
        # An import that Session open hands to another thread or task has no
        # Session open frame on its stack, so this test does not see it.
        before_listing = server.initialize()
        session_id, _ = server.open_session()
        server.poll(
            "mcp_catalog/read",
            {"sessionId": session_id},
            lambda result: all(source["tools"] for source in result["mcp"]["sources"]),
        )
        # The SDK may load at the listing or at the call; nothing requires it.
        server.run_turn(session_id, "call both MCP servers")
    finally:
        server.stop()

    assert before_listing.target_runtime, "the target runtime was not preloaded"
    assert before_listing.packages == [], server.first_imports()
    assert server.first_imports_inside(_session_open_frames()) == [], (
        server.first_imports()
    )
    assert "tools/list" in stdio_lists.read_text().splitlines()
    assert "tools/list" in backend.http_mcp_methods
    assert "tools/call" in backend.http_mcp_methods
    assert len(backend.tool_results) == 1
    assert "from-stdio" in backend.tool_results[0]
    assert "from-http" in backend.tool_results[0]


@pytest.mark.timeout(120)
def test_connector_listing_and_first_call_load_none_of_the_mcp_sdk(
    tmp_path: Path, backend: _FakeBackend
) -> None:
    backend.connectors = [_CONNECTOR]
    backend.code = (
        "async function main() { "
        "return await tools.connector_fake_issues.search({query: 'q'}); }"
    )
    server = _start_app_server(tmp_path, backend.port, connectors=True)
    try:
        initialized = server.initialize()
        session_id, opened = server.open_session()
        _, listed = server.poll(
            "connector_catalog/read",
            {"sessionId": session_id},
            lambda result: (
                [
                    (source["status"], [tool["name"] for tool in source["tools"]])
                    for source in result["session"]["sources"]
                ]
                == [("connected", ["search"])]
            ),
        )
        after_call = server.run_turn(session_id, "call the connector")
    finally:
        server.stop()

    assert initialized.target_runtime, "the target runtime was not preloaded"
    assert [call["body"]["params"]["name"] for call in backend.gateway_calls] == [
        "search"
    ]
    assert len(backend.tool_results) == 1
    assert "issue for q" in backend.tool_results[0]
    # Connectors list from the bootstrap and call the gateway over plain HTTP
    # JSON-RPC, without the SDK. Calling them through the mistralai 3.x gateway
    # MCP client (HAR-1715) would load it at the first connector call: that
    # change updates these assertions and ``_target_preload``'s docstring.
    assert opened.packages == [], server.first_imports()
    assert listed.packages == [], server.first_imports()
    assert after_call.packages == [], server.first_imports()
