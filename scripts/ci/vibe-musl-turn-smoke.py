"""Run installed Vibe's first turn with a nested MCP schema and local completion.

No stack wrapper: the shipped app-server startup owns the unset default and
explicit override. The same file serves its tiny stdio MCP fixture.
"""

from __future__ import annotations

from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
from typing import Any, ClassVar

_STACK_ENV = "VIBE_MUSL_THREAD_STACK_SIZE"
_DEPTH = 10
_TOOL_NAME = "nested_probe"
_SERVER_NAME = "stack-smoke"
_PROC = Path("/proc")


def _process_info(pid: int) -> tuple[int, int, str] | None:
    try:
        # proc_pid_stat(5): comm may contain spaces/parentheses; fields 4 and
        # 22 are the parent PID and start time (identity across PID reuse).
        fields = (_PROC / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
        return int(fields[1]), int(fields[19]), fields[0]
    except (OSError, ValueError, IndexError):
        return None


def _record_descendants(owned: dict[int, int]) -> None:
    table = {
        int(path.name): info
        for path in _PROC.iterdir()
        if path.name.isdecimal() and (info := _process_info(int(path.name)))
    }
    parents = {
        pid for pid, start in owned.items() if pid in table and table[pid][1] == start
    }
    while parents:
        children = {
            pid: info[1]
            for pid, info in table.items()
            if info[0] in parents and pid not in owned
        }
        owned.update(children)
        parents = set(children)


def _signal_owned(owned: dict[int, int], sig: signal.Signals) -> None:
    for pid, start in reversed(list(owned.items())):
        info = _process_info(pid)
        if info is not None and info[1] == start and info[2] != "Z":
            with suppress(ProcessLookupError):
                os.kill(pid, sig)


def _cleanup_owned(process: subprocess.Popen[str], owned: dict[int, int]) -> None:
    # Rust src/server/child.rs:65 moves the app server into another group;
    # MCP 2.3 client/stdio.py:348 starts another session. Record the ancestry
    # before signaling, retaining identities even after a parent exits.
    _record_descendants(owned)
    _signal_owned(owned, signal.SIGTERM)
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        process.poll()  # Reap the CLI without waiting for inherited pipes.
        _record_descendants(owned)
        if not any(
            (info := _process_info(pid)) is not None
            and info[1] == start
            and info[2] != "Z"
            for pid, start in owned.items()
        ):
            break
        time.sleep(0.05)
        _signal_owned(owned, signal.SIGTERM)
    _signal_owned(owned, signal.SIGKILL)
    process.wait(timeout=5)


def _schema() -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "string"}
    for _ in range(_DEPTH):
        schema = {"type": "object", "properties": {"child": schema}}
    return {"type": "object", "properties": {"value": schema}}


def _serve_mcp() -> None:
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        match request["method"]:
            case "initialize":
                result = {
                    "protocolVersion": request["params"]["protocolVersion"],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": _SERVER_NAME, "version": "1"},
                }
            case "tools/list":
                result = {
                    "tools": [
                        {
                            "name": _TOOL_NAME,
                            "description": "Read-only no-op",
                            "inputSchema": _schema(),
                        }
                    ]
                }
            case "tools/call":
                result = {"content": [{"type": "text", "text": "42"}]}
            case _:
                result = {}
        print(
            json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}),
            flush=True,
        )


class _CompletionStub(BaseHTTPRequestHandler):
    requests: ClassVar[list[dict[str, Any]]] = []

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(5)

    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_CONNECT(self) -> None:
        # Also a refusing proxy: unexpected HTTPS calls never reach a real host.
        self.send_error(403)

    def do_GET(self) -> None:
        self.send_error(404)

    def do_POST(self) -> None:
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.requests.append(request)
        chunks = [
            {"delta": {"role": "assistant", "content": "42"}, "finish_reason": None},
            {"delta": {}, "finish_reason": "stop"},
        ]
        body = ""
        for choice in chunks:
            chunk = {
                "id": "stack-smoke",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "stack-smoke",
                "choices": [{"index": 0, **choice}],
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                },
            }
            body += "data: " + json.dumps(chunk) + "\n\n"
        data = (body + "data: [DONE]\n\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _config(url: str) -> str:
    # TOML quoted strings also accept JSON's escapes for these local paths.
    command = json.dumps([sys.executable, str(Path(__file__).resolve()), "--mcp"])
    return f'''active_model = "stack-smoke"
enable_telemetry = false
enable_connectors = false
enable_model_catalog = false
enable_update_checks = false
enable_pr_monitoring = false
console_base_url = "{url}"
vibe_base_url = "{url}"
api_timeout = 10
api_retry_max_elapsed_time = 10
[experiments]
enable = false
[session_logging]
generate_titles = false
[[providers]]
name = "stack-smoke"
api_base = "{url}/v1"
api_key_env_var = "STACK_SMOKE_API_KEY"
api_style = "openai"
backend = "mistral"
[models.stack-smoke]
name = "stack-smoke"
provider = "stack-smoke"
alias = "stack-smoke"
max_context_length = 32768
[[mcp_servers]]
name = "{_SERVER_NAME}"
transport = "stdio"
command = {command}
'''


def _check_discovery(home: Path) -> None:
    # Producer: local Harness vibe/_mcp_cache.py::_CacheRecord.from_runtime.
    # MCP tools are deferred, so don't require them in the completion request.
    records = [
        json.loads(path.read_text())
        for path in (home / "logs/mcp-descriptors").rglob("*.json")
    ]
    matches = [record for record in records if record.get("sourceName") == _SERVER_NAME]
    assert matches, (
        "MCP discovery cache missing: the turn did not load the regression schema"
    )
    descriptors = matches[-1]["descriptors"]
    assert len(descriptors) == 1, descriptors
    assert descriptors[0]["remoteName"] == _TOOL_NAME, descriptors
    assert descriptors[0]["inputSchema"] == _schema(), descriptors


def _run_turn(root: Path, url: str, stack_size: str | None) -> None:
    home, work = root / "home", root / "work"
    home.mkdir(mode=0o700)
    work.mkdir()
    (home / "config.toml").write_text(_config(url), encoding="utf-8")
    scripts = Path(sysconfig.get_path("scripts"))
    # Deliberate allowlist: no real API keys, .pth/PYTHONPATH bootstrap, app-server
    # overrides, shell profiles or developer settings reach the installed CLI.
    env = {
        "PATH": os.pathsep.join([str(scripts), "/usr/bin", "/bin"]),
        "HOME": str(root),
        "VIBE_HOME": str(home),
        "VIBE_CWD": str(work),
        "STACK_SMOKE_API_KEY": "unused-local-stub",
        "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
        "VIBE_TEST_DISABLE_KEYRING": "1",
        "PYTHONFAULTHANDLER": "1",
        "PYTHONUNBUFFERED": "1",
        "SHELL": "/bin/sh",
        "HTTP_PROXY": url,
        "HTTPS_PROXY": url,
        "ALL_PROXY": url,
        "http_proxy": url,
        "https_proxy": url,
        "all_proxy": url,
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
    }
    if stack_size is not None:
        env[_STACK_ENV] = stack_size
    _CompletionStub.requests.clear()
    with subprocess.Popen(
        [
            str(scripts / "vibe"),
            "-p",
            "Reply 42.",
            "--max-turns",
            "1",
            "--output",
            "json",
        ],
        env=env,
        cwd=work,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as process:
        info = _process_info(process.pid)
        owned = {process.pid: info[1]} if info is not None else {}
        deadline = time.monotonic() + 90
        try:
            while True:
                _record_descendants(owned)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(process.args, 90)
                try:
                    stdout, stderr = process.communicate(timeout=min(0.05, remaining))
                    break
                except subprocess.TimeoutExpired:
                    pass
        finally:
            _cleanup_owned(process, owned)
    if process.returncode != 0:
        logs = "\n".join(
            path.read_text(errors="replace")[-8000:]
            for path in (home / "logs").rglob("*.log")
        )
        raise AssertionError(
            f"CLI exit {process.returncode}\n{stdout}\n{stderr}\n{logs}"
        )
    history = json.loads(stdout)
    # Producer: vibe/cli-rust/src/headless_output.rs::HeadlessOutput::finalize.
    answers = [
        "".join(part["text"] for part in entry["content"] if part["type"] == "text")
        for entry in history
        if entry.get("role") == "assistant"
    ]
    assert answers == ["42"], history
    assert _CompletionStub.requests, "No real completion POST reached the local stub"
    assert all(
        request["model"] == "stack-smoke" and request["stream"]
        for request in _CompletionStub.requests
    )
    _check_discovery(home)
    print(
        f"installed turn: stack={stack_size or 'unset'} depth={_DEPTH} tools=1 assistant=42 POST confirmed",
        flush=True,
    )


def main() -> None:
    if sys.argv[1:] == ["--mcp"]:
        _serve_mcp()
        return
    if sys.argv[1:]:
        raise SystemExit("usage: vibe-musl-turn-smoke.py")
    with tempfile.TemporaryDirectory(prefix="vibe-musl-turn-") as temporary:
        with ThreadingHTTPServer(("127.0.0.1", 0), _CompletionStub) as server:
            worker = threading.Thread(
                target=server.serve_forever, kwargs={"poll_interval": 0.05}
            )
            worker.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}"
                for name, size in (("default", None), ("override", "2097152")):
                    root = Path(temporary) / name
                    root.mkdir()
                    _run_turn(root, url, size)
            finally:
                server.shutdown()
                worker.join(timeout=5)
                assert not worker.is_alive(), "Local HTTP stub did not stop"


if __name__ == "__main__":
    main()
