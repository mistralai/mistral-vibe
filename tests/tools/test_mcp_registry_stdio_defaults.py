"""MCP stdio discovery for a client's session starts the server as the session
does: the program the client's ``PATH`` finds, the client's variables, the
session folder by default. Its tools are kept under that program, so sessions
whose ``PATH``s find different programs never list each other's.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import textwrap
import threading
from typing import Any

import pytest

import mistralai_vibe_local_harness.vibe as harness
from vibe.core.config import MCPStdio
from vibe.core.tools.mcp import registry as registry_module
from vibe.core.tools.mcp.registry import MCPRegistry
from vibe.core.tools.mcp.stdio_defaults import MCPStdioDefaults

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the programs are POSIX scripts"
)

_PROGRAM = "qa-mcp"
# A stdio MCP server on the standard library: lists one tool, ``TOOL``, and
# notes the variables and folder it started with in ``REPORT``.
_SERVER = """#!{python}
import json, os, sys

with open({report!r}, "a", encoding="utf-8") as report:
    report.write(json.dumps({{
        "HOME": os.environ.get("HOME"),
        "PATH": os.environ.get("PATH"),
        "QA_PROCESS_ONLY": os.environ.get("QA_PROCESS_ONLY"),
        "cwd": os.getcwd(),
    }}) + "\\n")
while line := sys.stdin.readline():
    request = json.loads(line)
    if "id" not in request:
        continue
    method = request["method"]
    if method == "initialize":
        result = {{
            "protocolVersion": request["params"]["protocolVersion"],
            "capabilities": {{"tools": {{}}}},
            "serverInfo": {{"name": "qa", "version": "1"}},
        }}
    elif method == "tools/list":
        result = {{"tools": [{{"name": {tool!r}, "inputSchema": {{"type": "object"}}}}]}}
    else:
        result = {{}}
    sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": request["id"], "result": result}}) + "\\n")
    sys.stdout.flush()
"""


def _install(folder: Path, *, tool: str, report: Path) -> Path:
    """``qa-mcp`` in ``folder``, listing ``tool``."""
    folder.mkdir(parents=True)
    program = folder / _PROGRAM
    program.write_text(
        textwrap.dedent(_SERVER).format(
            python=sys.executable, report=str(report), tool=tool
        ),
        encoding="utf-8",
    )
    program.chmod(0o755)
    return program


def _server(cwd: Path | None = None) -> MCPStdio:
    return MCPStdio(
        name="qa",
        transport="stdio",
        command=[_PROGRAM],
        env={"QA_CONFIGURED": "1"},
        cwd=None if cwd is None else str(cwd),
        startup_timeout_sec=30.0,
    )


def _defaults(session: Path, *, path: str, home: Path) -> MCPStdioDefaults:
    return MCPStdioDefaults(cwd=session, env={"PATH": path, "HOME": str(home)})


def _starts(report: Path) -> list[dict[str, str | None]]:
    if not report.exists():
        return []
    return [json.loads(line) for line in report.read_text().splitlines()]


@pytest.mark.asyncio
async def test_a_client_sessions_discovery_starts_the_server_with_its_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: This process has its own ``HOME``, ``PATH`` and a variable
      only it has; a client's ``PATH`` finds ``qa-mcp``, this process's does
      not.
    *Do*: Discover the server for the client's session.
    *Assert*: It lists the server's tools; the server started with the
      client's ``HOME`` and ``PATH``, in the session folder, without the
      variable only this process has.
    """
    # Prepare
    report = tmp_path / "starts.jsonl"
    client_bin = tmp_path / "client" / "bin"
    _install(client_bin, tool="from_client", report=report)
    client_home = tmp_path / "client" / "home"
    session = tmp_path / "session"
    session.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "process-home"))
    monkeypatch.setenv("QA_PROCESS_ONLY", "process")
    client_path = f"{client_bin}{os.pathsep}/usr/bin{os.pathsep}/bin"
    registry = MCPRegistry(
        stdio_defaults=_defaults(session, path=client_path, home=client_home)
    )

    # Do
    tools = await registry.get_tools_async([_server()])

    # Assert
    assert registry.pop_failed() == {}
    assert [tool.name for tool in registry.descriptors_for("qa")] == ["from_client"]
    assert tools
    assert _starts(report) == [
        {
            "HOME": str(client_home),
            "PATH": client_path,
            "QA_PROCESS_ONLY": None,
            "cwd": os.path.realpath(session),
        }
    ]


@pytest.mark.asyncio
async def test_sessions_whose_paths_find_different_programs_list_their_own_tools(
    tmp_path: Path,
) -> None:
    """*Prepare*: Two clients' ``PATH``s each find their own ``qa-mcp``; a
      third's finds none. One descriptor cache on disk for all of them.
    *Do*: Discover the same server config for each, in turn.
    *Assert*: Each lists the tools of the program its ``PATH`` finds, never
      the other's cached ones; the third's server is not found on its
      ``PATH`` and never started.
    """
    # Prepare
    report = tmp_path / "starts.jsonl"
    home = tmp_path / "home"
    session = tmp_path / "session"
    session.mkdir()
    a_bin = tmp_path / "a" / "bin"
    b_bin = tmp_path / "b" / "bin"
    _install(a_bin, tool="from_a", report=report)
    _install(b_bin, tool="from_b", report=report)
    empty_bin = tmp_path / "empty" / "bin"
    empty_bin.mkdir(parents=True)
    cache = tmp_path / "descriptors"

    def registry(folder: Path) -> MCPRegistry:
        return MCPRegistry(
            descriptor_cache_root=cache,
            stdio_defaults=_defaults(session, path=str(folder), home=home),
        )

    # Do
    a = registry(a_bin)
    await a.get_tools_async([_server()])
    b = registry(b_bin)
    await b.get_tools_async([_server()])
    a_again = registry(a_bin)
    await a_again.get_tools_async([_server()])
    nowhere = registry(empty_bin)
    await nowhere.get_tools_async([_server()])

    # Assert
    assert [tool.name for tool in a.descriptors_for("qa")] == ["from_a"]
    assert [tool.name for tool in b.descriptors_for("qa")] == ["from_b"]
    # From the disk cache: a's program did not start again.
    assert [tool.name for tool in a_again.descriptors_for("qa")] == ["from_a"]
    assert len(_starts(report)) == 2
    assert nowhere.descriptors_for("qa") == ()
    assert nowhere.pop_failed() == {
        "qa": f"MCP stdio server command {_PROGRAM!r} was not found on the session PATH"
    }


@pytest.mark.asyncio
async def test_a_configured_folder_wins_over_the_session_folder(tmp_path: Path) -> None:
    """*Prepare*: A server whose config names its folder, as every plugin's
      server does.
    *Do*: Discover it for a client's session.
    *Assert*: It started in its own folder, not the session's.
    """
    # Prepare
    report = tmp_path / "starts.jsonl"
    client_bin = tmp_path / "bin"
    _install(client_bin, tool="tool", report=report)
    own = tmp_path / "plugin-root"
    own.mkdir()
    session = tmp_path / "session"
    session.mkdir()
    registry = MCPRegistry(
        stdio_defaults=_defaults(session, path=str(client_bin), home=tmp_path)
    )

    # Do
    await registry.get_tools_async([_server(cwd=own)])

    # Assert
    assert [start["cwd"] for start in _starts(report)] == [os.path.realpath(own)]


@pytest.mark.asyncio
async def test_discovery_starts_the_program_the_client_path_finds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A client's ``PATH`` finds ``qa-mcp`` in its own folder.
    *Do*: Discover the server, whose config names the bare command with an
      argument, for the client's session.
    *Assert*: Discovery starts the program found there, by its full path,
      with the configured argument: on Windows the SDK would otherwise search
      this process's ``PATH``.
    """
    # Prepare
    client_bin = tmp_path / "bin"
    program = _install(client_bin, tool="tool", report=tmp_path / "starts.jsonl")
    started: list[list[str]] = []

    async def list_tools_stdio(command: list[str], **_: Any) -> list[Any]:
        started.append(command)
        return []

    monkeypatch.setattr(registry_module, "list_tools_stdio", list_tools_stdio)
    server = _server().model_copy(update={"args": ["--flag"]})
    registry = MCPRegistry(
        stdio_defaults=_defaults(tmp_path, path=str(client_bin), home=tmp_path)
    )

    # Do
    await registry.get_tools_async([server])

    # Assert
    assert started == [[str(program), "--flag"]]


@pytest.mark.asyncio
async def test_the_command_lookup_runs_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A command lookup that waits until the test releases it, as
      a slow file system would.
    *Do*: Start discovery; once the lookup waits, release it from the loop.
    *Assert*: The lookup ran on another thread than the loop's and was
      released by the loop, which it therefore never blocked.
    """
    # Prepare
    client_bin = tmp_path / "bin"
    _install(client_bin, tool="tool", report=tmp_path / "starts.jsonl")
    looking_up, release = threading.Event(), threading.Event()
    lookup_threads: list[int] = []
    released: list[bool] = []
    real_lookup = harness.stdio_command

    def slow_lookup(command: str, search_path: str | None) -> str:
        lookup_threads.append(threading.get_ident())
        looking_up.set()
        # Bounded: on the loop, nothing could release it, so it times out.
        released.append(release.wait(timeout=5))
        return real_lookup(command, search_path)

    async def list_tools_stdio(command: list[str], **_: Any) -> list[Any]:
        return []

    monkeypatch.setattr(harness, "stdio_command", slow_lookup)
    monkeypatch.setattr(registry_module, "list_tools_stdio", list_tools_stdio)
    registry = MCPRegistry(
        stdio_defaults=_defaults(tmp_path, path=str(client_bin), home=tmp_path)
    )
    loop_thread = threading.get_ident()

    # Do
    discovery = asyncio.create_task(registry.get_tools_async([_server()]))
    assert await asyncio.to_thread(looking_up.wait, 5)
    release.set()
    await discovery

    # Assert
    assert lookup_threads and lookup_threads[0] != loop_thread
    assert released == [True]
