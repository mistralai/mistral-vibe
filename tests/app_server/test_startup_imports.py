from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest

_SESSION_START_MODULES = (
    "vibe.app_server.stdio",
    "vibe.app_server._mcp_auth",
    "vibe.app_server.mcp_catalog",
    "vibe.app_server._unified_harness_backend_adapter",
    "vibe.core.tools.mcp.registry",
    "mistralai_vibe_local_harness.vibe",
)


@pytest.mark.timeout(60)
def test_session_start_modules_do_not_import_the_mcp_sdk() -> None:
    imports = "; ".join(f"import {module}" for module in _SESSION_START_MODULES)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            f"import sys; {imports}; "
            "assert 'mcp' not in sys.modules, 'MCP SDK imported at startup'",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, (
        f"{result.stderr}\nIf harness sources changed, run `uv sync` to restage them."
    )


@pytest.mark.timeout(60)
def test_importing_the_target_session_store_does_not_import_the_mcp_sdk() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import vibe.app_server._target_session_store; "
            "loaded = sorted({m.partition('.')[0] for m in sys.modules} "
            "& {'mcp', 'sse_starlette', 'starlette', 'uvicorn'}); "
            "assert not loaded, f'imported with the target runtime: {loaded}'",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, (
        f"{result.stderr}\nIf harness sources changed, run `uv sync` to restage them."
    )


@pytest.mark.timeout(60)
def test_session_start_modules_do_not_import_the_session_api() -> None:
    imports = "; ".join(f"import {module}" for module in _SESSION_START_MODULES)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            f"import sys; {imports}; "
            "loaded = sorted(m for m in sys.modules if 'session_api' in m); "
            "assert not loaded, f'Session API modules imported at startup: {loaded}'",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, (
        f"{result.stderr}\nIf harness sources changed, run `uv sync` to restage them."
    )


@pytest.mark.timeout(60)
def test_real_initialize_and_interval_first_use_do_not_import_croniter(
    tmp_path: Path,
) -> None:
    home = tmp_path / "vibe"
    home.mkdir(mode=0o700)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import asyncio
import json
import sys
from vibe.app_server.stdio import serve_stdio

class Reader:
    def __init__(self):
        self.lines = [json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "test", "version": "1"}, "capabilities": {}}}).encode() + b"\\n", b""]
    def readline(self):
        return self.lines.pop(0)

class Writer:
    def write(self, data):
        assert "result" in json.loads(data)
        assert "croniter" not in sys.modules
    def flush(self):
        pass

asyncio.run(serve_stdio(reader=Reader(), writer=Writer()))
from vibe.app_server._loop_schedule import ScheduledLoopSchedule
from vibe.app_server._unified_scheduled_loops import UnifiedScheduledLoops
from pathlib import Path
async def first_use():
    loops = UnifiedScheduledLoops(Path("unused.json"), persistent=lambda: False)
    interval = await loops.create_schedule(ScheduledLoopSchedule(interval_seconds=30, cron=None), "fixture interval")
    assert interval.interval_seconds == 30
    assert "croniter" not in sys.modules
    cron = await loops.create_schedule(ScheduledLoopSchedule(interval_seconds=None, cron="0 9 * * *"), "fixture calendar")
    assert cron.cron == "0 9 * * *"
    assert "croniter" in sys.modules
asyncio.run(first_use())
""",
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "HOME": str(tmp_path),
            "VIBE_HOME": str(home),
            "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
            "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
            "VIBE_TEST_DISABLE_KEYRING": "1",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.timeout(60)
def test_acp_entrypoint_and_initialize_defer_heavy_unused_modules(
    tmp_path: Path,
) -> None:
    home = tmp_path / "vibe"
    home.mkdir(mode=0o700)
    script = """
import atexit, sys
import vibe.acp.entrypoint as ep

assert "vibe.core.tools.builtins.web_fetch" not in sys.modules
_DEFERRED = (
    "bs4",
    "soupsieve",
    "markdownify",
    "vibe.app_server.web_tools._html",
    "vibe.app_server.web_tools._ssrf",
    "vibe.app_server._unified_harness_backend_adapter",
    "vibe.app_server._plugins",
    "vibe.core.plugins._native",
    "vibe.core.tools.builtins.windows_shell",
    "vibe.app_server._local_plugins_controller",
    "vibe.app_server._local_skills_controller",
)
atexit.register(
    lambda: (loaded := [m for m in _DEFERRED if m in sys.modules])
    and print(f"EAGER:{loaded}", file=sys.stderr)
)
ep.main()
"""
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=tmp_path,
        env={
            **os.environ,
            "HOME": str(tmp_path),
            "VIBE_HOME": str(home),
            "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
            "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
            "VIBE_TEST_DISABLE_KEYRING": "1",
        },
        text=True,
    )
    assert proc.stdin and proc.stdout and proc.stderr
    proc.stdin.write(
        '{"jsonrpc":"2.0","id":1,"method":"initialize","params":'
        '{"protocolVersion":1,"clientCapabilities":{},'
        '"clientInfo":{"name":"test","version":"1"}}}\n'
    )
    proc.stdin.flush()
    response = proc.stdout.readline()
    proc.stdin.close()
    proc.wait(timeout=30)
    stderr = proc.stderr.read()
    assert '"protocolVersion"' in response, (
        f"unexpected response: {response!r}\n{stderr}"
    )
    assert "EAGER:" not in stderr, stderr


def test_host_lazy_method_sets_match_controllers() -> None:
    from vibe.app_server._host import (
        LOCAL_PLUGIN_METHODS as HOST_PLUGIN_METHODS,
        LOCAL_SKILL_METHODS as HOST_SKILL_METHODS,
    )
    from vibe.app_server._local_plugins_controller import LOCAL_PLUGIN_METHODS
    from vibe.app_server._local_skills_controller import LOCAL_SKILL_METHODS

    assert HOST_PLUGIN_METHODS == LOCAL_PLUGIN_METHODS
    assert HOST_SKILL_METHODS == LOCAL_SKILL_METHODS
