"""Behavioral proof that target runtime foreground ``bash`` streams its output and stops on interrupt and stdio EOF."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, ExitStack, suppress
import io
import json
import os
from pathlib import Path
import shlex
import signal
import sys
from typing import Any, Self

import httpx
import pytest
import pytest_asyncio
import respx

from tests.app_server.backend_contract.conftest import (
    connect_backend_contract_client,
    read_session,
    until_idle,
)
from vibe.app_server import stdio
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import (
    CompletedEffectState,
    PublicEffectEntry,
    RunningEffectState,
    TextContentBlock,
)
from vibe.app_server.protocol import (
    AgentConfig,
    ClientCapabilities,
    ClientInfo,
    SessionOptions,
    SessionStartParams,
    SessionStartResponse,
    TurnInterruptParams,
    TurnStartParams,
    TurnStartResponse,
)
from vibe.app_server.transport import StdioJsonRpcTransport

pytestmark = [
    pytest.mark.one_path,
    pytest.mark.usefixtures("host_platform"),
    pytest.mark.skipif(
        sys.platform == "win32" or not hasattr(os, "mkfifo"),
        reason="POSIX process-group, signal, and FIFO semantics; Windows saved-Session lock is separate",
    ),
]

_READY_TIMEOUT_SECONDS = 4.0


@pytest.fixture(autouse=True)
def _opted_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    folder = tmp_path / "workspace"
    folder.mkdir()
    return folder


@pytest_asyncio.fixture
async def vibe_client(
    target_model: respx.Route,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
) -> AsyncIterator[AppServerClient]:
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )
    try:
        yield client
    finally:
        await client.close()


class _TeardownSignal:
    """Test-owned FIFO write end whose close wakes test children without PID signals."""

    def __init__(self, path: Path) -> None:
        self.path = path
        os.mkfifo(path)
        dummy_read_fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            self._write_fd: int | None = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
        finally:
            os.close(dummy_read_fd)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()

    def release(self) -> None:
        if self._write_fd is not None:
            fd, self._write_fd = self._write_fd, None
            with suppress(OSError):
                os.close(fd)


class _OwnedProcessWatch:
    """Identity-safe readiness and exit watch backed by a process-owned FIFO write FD.

    Because the OS kernel closes the process's file descriptors on exit before
    entering Linux zombie state, EOF on the read end proves the specific
    process instance exited without ``os.kill(pid, 0)`` or PID reuse risk.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        os.mkfifo(path)
        self._read_fd: int | None = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        self._ready = False
        self._exited = False
        self._buffer = bytearray()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    async def wait_ready(
        self, *, timeout: float | None = _READY_TIMEOUT_SECONDS
    ) -> None:
        assert self._read_fd is not None
        async with asyncio.timeout(timeout):
            while b"ready\n" not in self._buffer:
                try:
                    chunk = os.read(self._read_fd, 64)
                except BlockingIOError:
                    await asyncio.sleep(0.02)
                    continue
                if chunk:
                    self._buffer.extend(chunk)
                    continue
                await asyncio.sleep(0.02)
        self._ready = True

    def is_alive(self) -> bool:
        if not self._ready or self._exited or self._read_fd is None:
            return False
        try:
            chunk = os.read(self._read_fd, 64)
        except BlockingIOError:
            return True
        if chunk == b"":
            self._exited = True
            return False
        return True

    async def wait_for_exit(self) -> bool:
        if not self._ready:
            return False
        while self.is_alive():
            await asyncio.sleep(0.02)
        return True

    def close(self) -> None:
        if self._read_fd is not None:
            fd, self._read_fd = self._read_fd, None
            with suppress(OSError):
                os.close(fd)


def _watched_process_script(
    watch_path: Path,
    stop_path: Path,
    *,
    ignore_sigterm: bool = False,
    sigterm_marker: tuple[Path, str] | None = None,
    child_script: str | None = None,
) -> str:
    """Build a non-blocking watched Python process script.

    Uses ``O_WRONLY | O_NONBLOCK`` on the watch FIFO so a late starter exits
    immediately with ``ENXIO`` if teardown already closed the reader, and
    checks ``os.read(stop_fd, 1) == b""`` before ``select`` so a late starter
    exits immediately if the teardown writer already closed.
    """
    lines = ["import os, pathlib, select, signal, subprocess, sys, time"]
    if ignore_sigterm:
        lines.append("signal.signal(signal.SIGTERM, signal.SIG_IGN)")
    elif sigterm_marker is not None:
        marker_path, marker_text = sigterm_marker
        lines.extend([
            "def _on_term(_sig, _frame):",
            f"    pathlib.Path({str(marker_path)!r}).write_text({marker_text!r}, encoding='utf-8')",
            "    sys.exit(0)",
            "signal.signal(signal.SIGTERM, _on_term)",
        ])
    lines.extend([
        "try:",
        f"    alive_fd = os.open({str(watch_path)!r}, os.O_WRONLY | os.O_NONBLOCK)",
        f"    stop_fd = os.open({str(stop_path)!r}, os.O_RDONLY | os.O_NONBLOCK)",
        "except OSError:",
        "    sys.exit(0)",
        "try:",
        "    if os.read(stop_fd, 1) == b'':",
        "        sys.exit(0)",
        "except BlockingIOError:",
        "    pass",
        "try:",
        "    os.write(alive_fd, b'ready\\n')",
        "except OSError:",
        "    sys.exit(0)",
    ])
    if child_script is not None:
        lines.extend([
            f"child = subprocess.Popen([sys.executable, '-c', {child_script!r}])",
            "child.wait()",
            "sys.exit(0)",
        ])
    else:
        lines.extend([
            "deadline = time.monotonic() + 30.0",
            "while True:",
            "    try:",
            "        if os.read(stop_fd, 1) == b'':",
            "            sys.exit(0)",
            "    except BlockingIOError:",
            "        pass",
            "    remaining = deadline - time.monotonic()",
            "    if remaining <= 0:",
            "        break",
            "    select.select([stop_fd], [], [], remaining)",
        ])
    return "\n".join(lines) + "\n"


def _exec_python_command(script: str) -> str:
    return f"exec {shlex.quote(sys.executable)} -c {shlex.quote(script)}"


def _bash_tool_call(
    build: Callable[..., httpx.Response],
    command: str,
    *,
    timeout_seconds: int | None = None,
) -> httpx.Response:
    arguments: dict[str, Any] = {"command": command}
    if timeout_seconds is not None:
        arguments["timeout_seconds"] = timeout_seconds
    return build(
        "",
        tool_calls=[
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "bash", "arguments": json.dumps(arguments)},
            }
        ],
    )


def _sigterm_ignoring_child_command(
    leader_watch: _OwnedProcessWatch,
    child_watch: _OwnedProcessWatch,
    teardown: _TeardownSignal,
) -> str:
    child_script = _watched_process_script(
        child_watch.path, teardown.path, ignore_sigterm=True
    )
    leader_script = _watched_process_script(
        leader_watch.path, teardown.path, child_script=child_script
    )
    return _exec_python_command(leader_script)


async def _start_auto_approved_session(client: AppServerClient, workspace: Path) -> str:
    started = SessionStartResponse.model_validate(
        await client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(cwd=str(workspace), auto_approve=True)
            ),
        )
    )
    return started.state.session.id


async def _start_turn(client: AppServerClient, session_id: str, text: str) -> str:
    started = TurnStartResponse.model_validate(
        await client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id, message=[TextContentBlock(text=text)]
            ),
        )
    )
    return started.turn.id


def _open_pipe_pair(
    stack: AsyncExitStack,
) -> tuple[io.BufferedReader, io.BufferedWriter]:
    read_fd, write_fd = os.pipe()
    try:
        reader = os.fdopen(read_fd, "rb")
    except BaseException:
        os.close(read_fd)
        os.close(write_fd)
        raise
    stack.enter_context(reader)
    try:
        writer = os.fdopen(write_fd, "wb")
    except BaseException:
        os.close(write_fd)
        raise
    stack.enter_context(writer)
    return reader, writer


async def _stop_task(task: asyncio.Task[Any]) -> None:
    if not task.done():
        task.cancel()
    with suppress(asyncio.CancelledError, Exception):
        await asyncio.wait_for(task, timeout=3.0)


async def _close_client(client: AppServerClient) -> None:
    with suppress(Exception):
        await asyncio.wait_for(client.close(), timeout=3.0)


@pytest.mark.asyncio
async def test_interrupting_a_target_turn_stops_foreground_bash_and_in_group_child(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """In-memory backend-contract proof of the ``turn/interrupt`` (Esc) path."""
    with ExitStack() as stack:
        leader_watch = stack.enter_context(
            _OwnedProcessWatch(workspace / "leader.fifo")
        )
        child_watch = stack.enter_context(_OwnedProcessWatch(workspace / "child.fifo"))
        teardown = stack.enter_context(_TeardownSignal(workspace / "teardown.fifo"))

        target_model.mock(
            side_effect=[
                _bash_tool_call(
                    backend_contract_mistral_response,
                    _sigterm_ignoring_child_command(
                        leader_watch, child_watch, teardown
                    ),
                ),
                backend_contract_mistral_response("After interrupt"),
            ]
        )

        session_id = await _start_auto_approved_session(vibe_client, workspace)
        turn_id = await _start_turn(vibe_client, session_id, "run long command")

        async with asyncio.timeout(_READY_TIMEOUT_SECONDS):
            await leader_watch.wait_ready(timeout=None)
            await child_watch.wait_ready(timeout=None)
        assert leader_watch.is_alive()
        assert child_watch.is_alive()

        await vibe_client.request(
            "turn/interrupt",
            TurnInterruptParams(session_id=session_id, expected_turn_id=turn_id),
        )
        async with asyncio.timeout(5.0):
            await until_idle(vibe_client, session_id)
            assert await leader_watch.wait_for_exit()
            assert await child_watch.wait_for_exit()

        state = (await read_session(vibe_client, session_id)).state
        turns = state.turns or []
        assert turns[-1].id == turn_id
        assert turns[-1].status.value == "interrupted"

        # The Session remains usable for a subsequent Turn after interruption.
        follow_up_id = await _start_turn(vibe_client, session_id, "follow up")
        await until_idle(vibe_client, session_id)
        updated = (await read_session(vibe_client, session_id)).state
        assert (updated.turns or [])[-1].id == follow_up_id
        assert (updated.turns or [])[-1].status.value == "completed"


@pytest.mark.asyncio
async def test_interrupting_a_target_turn_grants_sigterm_grace_to_foreground_bash(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """Preserves POSIX ``SIGTERM`` grace on ``turn/interrupt`` before ``SIGKILL``."""
    with ExitStack() as stack:
        process_watch = stack.enter_context(
            _OwnedProcessWatch(workspace / "grace.fifo")
        )
        teardown = stack.enter_context(
            _TeardownSignal(workspace / "grace-teardown.fifo")
        )
        cleaned_file = workspace / "cleaned.txt"

        command = _exec_python_command(
            _watched_process_script(
                process_watch.path,
                teardown.path,
                sigterm_marker=(cleaned_file, "cleaned"),
            )
        )
        target_model.mock(
            side_effect=[
                _bash_tool_call(backend_contract_mistral_response, command),
                backend_contract_mistral_response("Unreachable"),
            ]
        )

        session_id = await _start_auto_approved_session(vibe_client, workspace)
        turn_id = await _start_turn(
            vibe_client, session_id, "run command with term cleanup"
        )
        await process_watch.wait_ready()
        assert process_watch.is_alive()

        await vibe_client.request(
            "turn/interrupt",
            TurnInterruptParams(session_id=session_id, expected_turn_id=turn_id),
        )
        async with asyncio.timeout(5.0):
            await until_idle(vibe_client, session_id)
            assert await process_watch.wait_for_exit()

        state = (await read_session(vibe_client, session_id)).state
        assert (state.turns or [])[-1].status.value == "interrupted"
        assert cleaned_file.read_text(encoding="utf-8") == "cleaned"


@pytest.mark.asyncio
async def test_stdio_eof_stops_foreground_bash_and_exits_server_boundedly(
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
) -> None:
    """Real ``StdioJsonRpcTransport`` + ``serve_stdio`` OS-pipe EOF teardown proof."""
    async with AsyncExitStack() as stack:
        leader_watch = stack.enter_context(
            _OwnedProcessWatch(workspace / "eof-leader.fifo")
        )
        child_watch = stack.enter_context(
            _OwnedProcessWatch(workspace / "eof-child.fifo")
        )
        teardown = stack.enter_context(_TeardownSignal(workspace / "eof-teardown.fifo"))

        target_model.mock(
            side_effect=[
                _bash_tool_call(
                    backend_contract_mistral_response,
                    _sigterm_ignoring_child_command(
                        leader_watch, child_watch, teardown
                    ),
                ),
                backend_contract_mistral_response("Unreachable"),
            ]
        )

        server_in, client_out = _open_pipe_pair(stack)
        client_in, server_out = _open_pipe_pair(stack)
        client = AppServerClient(StdioJsonRpcTransport(client_in, client_out))
        stack.push_async_callback(_close_client, client)
        stack.callback(server_out.close)
        server_task = asyncio.create_task(
            stdio.serve_stdio(reader=server_in, writer=server_out)
        )
        stack.push_async_callback(_stop_task, server_task)
        stack.callback(client_out.close)
        stack.callback(teardown.release)

        await client.start()
        await client.initialize(
            ClientInfo(name="stdio-eof-test", version="0"),
            ClientCapabilities(callback_kinds=["approval"]),
        )
        await client.notify("initialized")
        session_id = await _start_auto_approved_session(client, workspace)
        await _start_turn(client, session_id, "run until client disappears")

        async with asyncio.timeout(_READY_TIMEOUT_SECONDS):
            await leader_watch.wait_ready(timeout=None)
            await child_watch.wait_ready(timeout=None)
        assert leader_watch.is_alive()
        assert child_watch.is_alive()

        # Closing the client write pipe sends real OS EOF to serve_stdio.
        client_out.close()

        # Shield only inside this deadline so timeout unwinds teardown.release()
        # before _stop_task cancels serve_stdio.
        async with asyncio.timeout(6.0):
            await asyncio.shield(server_task)
            assert await leader_watch.wait_for_exit()
            assert await child_watch.wait_for_exit()


@pytest.mark.asyncio
async def test_target_foreground_bash_timeout_kills_immediately_without_running_sigterm_trap(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """Preserves bounded immediate POSIX timeout ``SIGKILL`` and timeout response."""
    with ExitStack() as stack:
        leader_watch = stack.enter_context(
            _OwnedProcessWatch(workspace / "timeout-leader.fifo")
        )
        child_watch = stack.enter_context(
            _OwnedProcessWatch(workspace / "timeout-child.fifo")
        )
        teardown = stack.enter_context(
            _TeardownSignal(workspace / "timeout-teardown.fifo")
        )
        trapped_file = workspace / "trapped.txt"

        child_script = _watched_process_script(child_watch.path, teardown.path)
        leader_script = _watched_process_script(
            leader_watch.path,
            teardown.path,
            sigterm_marker=(trapped_file, "trapped"),
            child_script=child_script,
        )
        command = _exec_python_command(leader_script)

        command_timeout_seconds = 3
        target_model.mock(
            side_effect=[
                _bash_tool_call(
                    backend_contract_mistral_response,
                    command,
                    timeout_seconds=command_timeout_seconds,
                ),
                backend_contract_mistral_response("Timed out"),
            ]
        )

        session_id = await _start_auto_approved_session(vibe_client, workspace)
        await _start_turn(vibe_client, session_id, "run with short timeout")
        async with asyncio.timeout(_READY_TIMEOUT_SECONDS):
            await leader_watch.wait_ready(timeout=None)
            await child_watch.wait_ready(timeout=None)
        assert leader_watch.is_alive()
        assert child_watch.is_alive()

        # 30s command with 3s timeout must finish well within one shared 5s deadline.
        async with asyncio.timeout(5.0):
            await until_idle(vibe_client, session_id)
            assert await leader_watch.wait_for_exit()
            assert await child_watch.wait_for_exit()

        assert not trapped_file.exists()
        sent = json.loads(target_model.calls.last.request.content)["messages"]
        tool_messages = [m for m in sent if m.get("role") == "tool"]
        assert tool_messages
        tool_payload = json.loads(tool_messages[-1]["content"])["result"]
        assert tool_payload["error"]["name"] == "tool_timeout"
        assert (
            tool_payload["error"]["details"]["timeout_seconds"]
            == command_timeout_seconds
        )
        assert tool_payload["output"]["returncode"] == -signal.SIGKILL


async def _running_output(
    client: AppServerClient, session_id: str, needle: str
) -> RunningEffectState:
    """The state of the Session's running call, once its output holds ``needle``."""
    async with asyncio.timeout(_READY_TIMEOUT_SECONDS):
        while True:
            history = (await read_session(client, session_id)).state.history or []
            for entry in history:
                if (
                    isinstance(entry, PublicEffectEntry)
                    and isinstance(entry.state, RunningEffectState)
                    and needle in entry.state.output_text
                ):
                    return entry.state
            await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_a_running_target_bash_call_shows_what_it_printed_before_it_ends(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A target Session, and a model that runs a command printing a
    line, then waiting for a file before printing another.
    *Do*: Start the turn, read the Session until its running call shows the
    first line, then create the file.
    *Assert*: The call shows the first line while it still runs, without the
    second; once the turn completed, the settled call shows both lines, each
    once. This crosses the released Harness's
    executor, which gives the call its partial results target, the app server's
    runner, which publishes the output, and the projection that shows it.
    """
    # Prepare
    gate = workspace / "go"
    command = _exec_python_command(
        "import pathlib, sys, time\n"
        "sys.stdout.write('first line\\n')\n"
        "sys.stdout.flush()\n"
        f"gate = pathlib.Path({str(gate)!r})\n"
        "deadline = time.monotonic() + 30\n"
        "while not gate.exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.01)\n"
        "print('second line')\n"
    )
    target_model.mock(
        side_effect=[
            _bash_tool_call(backend_contract_mistral_response, command),
            backend_contract_mistral_response("Done"),
        ]
    )
    session_id = await _start_auto_approved_session(vibe_client, workspace)

    # Do
    await _start_turn(vibe_client, session_id, "run a command that prints")
    try:
        running = await _running_output(vibe_client, session_id, "first line")
    finally:
        gate.touch()
    await until_idle(vibe_client, session_id)

    # Assert
    assert running.output_text == "first line\n"
    state = (await read_session(vibe_client, session_id)).state
    assert (state.turns or [])[-1].status.value == "completed"
    (settled,) = [e for e in state.history or [] if isinstance(e, PublicEffectEntry)]
    assert isinstance(settled.state, CompletedEffectState)
    assert settled.state.output_text == "first line\nsecond line\n"
