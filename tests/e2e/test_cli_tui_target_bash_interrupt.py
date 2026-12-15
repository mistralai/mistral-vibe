"""Full-stack PTY Esc interruption on a target-runtime foreground bash command."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack, suppress
import io
import json
import os
from pathlib import Path
import shlex
import sys
import time
from types import TracebackType
from typing import Self

import pexpect
import pytest

from tests.e2e.common import (
    SpawnedVibeProcessFixture,
    drain_child_output,
    rendered_screen,
    send_ctrl_c_until_quit_confirmation,
    strip_ansi,
    wait_for_rendered_text,
    wait_for_request_count_while_draining_child_output,
    wait_for_session_ready,
    write_e2e_config,
)
from tests.e2e.mock_server import ChatCompletionsRequestPayload, StreamingMockServer
from vibe.app_server._runtime_host import stored_metadata
from vibe.app_server._runtime_host_port import TARGET_JOURNAL
from vibe.core.session.session_index import MESSAGES_FILENAME, METADATA_FILENAME

pytestmark = [
    pytest.mark.timeout(45),
    pytest.mark.skipif(
        sys.platform == "win32", reason="POSIX FIFO process watch and PTY"
    ),
]

_TURN_RUNNING_HINT = "to interrupt"


class _OwnedProcessWatch:
    """Identity-safe POSIX readiness and exit watch backed by a test-owned FIFO.

    The watched process opens the FIFO write end non-blockingly, writes one
    readiness byte, and holds the descriptor open until it exits. Closing that
    write end delivers EOF on the reader even when a dead child is still a
    zombie on Linux, avoiding PID-based polling or recycled-PID signals.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: int | None = None
        self._ready = False
        self._exited = False

    def __enter__(self) -> Self:
        os.mkfifo(self.path)
        try:
            self._fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK)
        except BaseException:
            with suppress(OSError):
                self.path.unlink()
            raise
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        if self._fd is not None:
            fd, self._fd = self._fd, None
            with suppress(OSError):
                os.close(fd)
        with suppress(OSError):
            self.path.unlink()

    def poll_ready(self) -> bool:
        if self._ready:
            return True
        assert self._fd is not None
        try:
            chunk = os.read(self._fd, 64)
        except BlockingIOError:
            return False
        if chunk:
            self._ready = True
            return True
        return False

    def poll_exited(self) -> bool:
        if not self._ready:
            raise AssertionError(f"{self.path.name} never became ready")
        if self._exited:
            return True
        assert self._fd is not None
        while True:
            try:
                chunk = os.read(self._fd, 64)
            except BlockingIOError:
                return False
            if chunk == b"":
                self._exited = True
                return True


class _TeardownSignal:
    """Test-owned FIFO whose write-end close wakes watched processes on cleanup."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._read_fd: int | None = None
        self._write_fd: int | None = None

    def __enter__(self) -> Self:
        os.mkfifo(self.path)
        try:
            self._read_fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK)
            self._write_fd = os.open(self.path, os.O_WRONLY | os.O_NONBLOCK)
        except BaseException:
            self._close_fds()
            with suppress(OSError):
                self.path.unlink()
            raise
        return self

    def release(self) -> None:
        if self._write_fd is not None:
            fd, self._write_fd = self._write_fd, None
            with suppress(OSError):
                os.close(fd)

    def _close_fds(self) -> None:
        self.release()
        if self._read_fd is not None:
            fd, self._read_fd = self._read_fd, None
            with suppress(OSError):
                os.close(fd)

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        self._close_fds()
        with suppress(OSError):
            self.path.unlink()


def _watched_process_script(
    watch_fifo: Path,
    teardown_fifo: Path,
    *,
    sleep_seconds: float,
    ignore_sigterm: bool = False,
    survived_marker: Path | None = None,
    child_script: str | None = None,
) -> str:
    lines = [
        "import errno, os, select, signal, subprocess, sys, time",
        "from pathlib import Path",
    ]
    if ignore_sigterm:
        lines.append("signal.signal(signal.SIGTERM, signal.SIG_IGN)")
    lines.extend([
        f"watch_path = {str(watch_fifo)!r}",
        f"stop_path = {str(teardown_fifo)!r}",
        "try:",
        "    watch_fd = os.open(watch_path, os.O_WRONLY | os.O_NONBLOCK)",
        "    os.write(watch_fd, b'R')",
        "except OSError:",
        "    raise SystemExit(0)",
        "try:",
        "    stop_fd = os.open(stop_path, os.O_RDONLY | os.O_NONBLOCK)",
        "except OSError:",
        "    raise SystemExit(0)",
    ])
    if child_script is not None:
        lines.append(f"subprocess.Popen([sys.executable, '-c', {child_script!r}])")
    lines.extend([
        f"deadline = time.monotonic() + {sleep_seconds!r}",
        "def stop_closed() -> bool:",
        "    try:",
        "        return os.read(stop_fd, 1) == b''",
        "    except OSError as exc:",
        "        return exc.errno != errno.EAGAIN",
        "if stop_closed():",
        "    raise SystemExit(0)",
        "while True:",
        "    remaining = deadline - time.monotonic()",
        "    if remaining <= 0:",
        "        break",
        "    ready, _, _ = select.select([stop_fd], [], [], remaining)",
        "    if ready and stop_closed():",
        "        raise SystemExit(0)",
    ])
    if survived_marker is not None:
        lines.append(
            f"Path({str(survived_marker)!r}).write_text('survived', encoding='utf-8')"
        )
    return "\n".join(lines)


def _sigterm_ignoring_child_command(
    leader_watch: _OwnedProcessWatch,
    child_watch: _OwnedProcessWatch,
    teardown: _TeardownSignal,
    survived_file: Path,
    *,
    sleep_seconds: float = 30.0,
) -> str:
    child_script = _watched_process_script(
        child_watch.path,
        teardown.path,
        sleep_seconds=sleep_seconds,
        ignore_sigterm=True,
        survived_marker=survived_file,
    )
    leader_script = _watched_process_script(
        leader_watch.path,
        teardown.path,
        sleep_seconds=sleep_seconds,
        child_script=child_script,
    )
    return f"exec {shlex.quote(sys.executable)} -c {shlex.quote(leader_script)}"


def _bash_tool_call_factory(
    command: str,
) -> Callable[[int, ChatCompletionsRequestPayload], list[dict[str, object]]]:
    arguments = json.dumps({"command": command})

    def factory(
        request_index: int, _payload: ChatCompletionsRequestPayload
    ) -> list[dict[str, object]]:
        if request_index == 0:
            return [
                StreamingMockServer.build_chunk(
                    created=1,
                    delta=StreamingMockServer.build_tool_call_delta(
                        call_id="call_target_bash_1",
                        tool_name="bash",
                        arguments=arguments,
                    ),
                    finish_reason=None,
                ),
                StreamingMockServer.build_chunk(
                    created=2,
                    delta={},
                    finish_reason="tool_calls",
                    usage={"prompt_tokens": 3, "completion_tokens": 4},
                ),
            ]
        return [
            StreamingMockServer.build_chunk(
                created=3,
                delta={"role": "assistant", "content": "Unexpected second turn"},
                finish_reason=None,
            ),
            StreamingMockServer.build_chunk(
                created=4,
                delta={},
                finish_reason="stop",
                usage={"prompt_tokens": 2, "completion_tokens": 2},
            ),
        ]

    return factory


def _wait_while_draining(
    child: pexpect.spawn,
    captured: io.StringIO,
    predicate: Callable[[], bool],
    *,
    timeout: float,
    waiting_for: str,
) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            drain_child_output(child, timeout=min(0.05, remaining))
        except pexpect.EOF as exc:
            rendered_tail = strip_ansi(captured.getvalue())[-1200:]
            raise AssertionError(
                f"Child exited while waiting for {waiting_for}.\n\n"
                f"Rendered tail:\n{rendered_tail}"
            ) from exc
    raise AssertionError(
        f"Timed out waiting for {waiting_for}.\n\n"
        f"Rendered screen:\n{rendered_screen(captured)}"
    )


def _assert_target_runtime_session(vibe_home: Path) -> None:
    session_root = vibe_home / "logs" / "session"
    assert session_root.is_dir(), f"No session log directory under {vibe_home}"
    legacy_dirs = sorted(
        entry.name
        for entry in session_root.iterdir()
        if entry.is_dir()
        and entry.name != "unified"
        and (
            entry.name.startswith("session_")
            or (entry / METADATA_FILENAME).is_file()
            or (entry / MESSAGES_FILENAME).is_file()
        )
    )
    assert legacy_dirs == [], (
        f"Expected no legacy session directories, found {legacy_dirs}"
    )
    unified_root = session_root / "unified"
    session_dirs = sorted(
        entry
        for entry in unified_root.iterdir()
        if entry.is_dir() and not entry.name.startswith(".")
    )
    assert len(session_dirs) == 1, (
        f"Expected one unified session directory, found {session_dirs}"
    )
    session_dir = session_dirs[0]
    meta = stored_metadata(session_dir)
    assert meta is not None and meta.get("runtime") == "target", (
        f"Expected target runtime metadata in {session_dir}, got {meta!r}"
    )
    assert (session_dir / TARGET_JOURNAL).is_file(), (
        f"Expected target journal at {session_dir / TARGET_JOURNAL}"
    )


def test_pty_esc_interrupts_target_runtime_bash_and_same_group_child(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    e2e_workdir: Path,
    spawned_vibe_process: SpawnedVibeProcessFixture,
) -> None:
    """Literal Esc in the real Rust TUI stops target foreground bash + child."""
    with ExitStack() as stack:
        leader_watch = stack.enter_context(
            _OwnedProcessWatch(tmp_path / "esc-leader.fifo")
        )
        child_watch = stack.enter_context(
            _OwnedProcessWatch(tmp_path / "esc-child.fifo")
        )
        teardown = stack.enter_context(_TeardownSignal(tmp_path / "esc-teardown.fifo"))
        survived_file = tmp_path / "esc-survived.txt"

        command = _sigterm_ignoring_child_command(
            leader_watch, child_watch, teardown, survived_file
        )
        server = StreamingMockServer(chunk_factory=_bash_tool_call_factory(command))
        server.start()
        stack.callback(server.stop, drain=True)

        vibe_home = tmp_path / "vibe-home"
        write_e2e_config(
            vibe_home, server.api_base, settings=("experimental_target_runtime = true",)
        )
        monkeypatch.setenv("MISTRAL_API_KEY", "fake-key")
        monkeypatch.setenv("VIBE_HOME", str(vibe_home))
        monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
        monkeypatch.setenv("VIBE_TEST_DISABLE_AUTO_TITLE", "1")
        monkeypatch.setenv("VIBE_TEST_DISABLE_MODEL_PROBE", "1")
        monkeypatch.setenv("VIBE_INPUT_GRACE_PERIOD_MS", "50")
        monkeypatch.setenv("VIBE_TYPING_GRACE_PERIOD_MS", "50")
        monkeypatch.setenv("TERM", "xterm-256color")

        child, captured = stack.enter_context(
            spawned_vibe_process(e2e_workdir, ["--auto-approve"])
        )
        # Release teardown before spawned_vibe_process unwinds so any surviving
        # command exits immediately without numeric PID signals.
        stack.callback(teardown.release)

        wait_for_session_ready(child, captured, timeout=15)
        child.send("Run the watched bash command")
        child.send("\r")

        wait_for_request_count_while_draining_child_output(
            child, captured, lambda: len(server.requests), expected_count=1, timeout=10
        )
        _wait_while_draining(
            child,
            captured,
            lambda: (
                leader_watch.poll_ready()
                and child_watch.poll_ready()
                and _TURN_RUNNING_HINT in rendered_screen(captured)
            ),
            timeout=10.0,
            waiting_for="watched bash leader, child, and active TUI turn",
        )
        assert not leader_watch.poll_exited()
        assert not child_watch.poll_exited()

        # Literal Escape key into the PTY while the target bash command runs.
        child.send("\x1b")

        _wait_while_draining(
            child,
            captured,
            lambda: leader_watch.poll_exited() and child_watch.poll_exited(),
            timeout=6.0,
            waiting_for="bounded exit of target bash leader and SIGTERM-ignoring child",
        )
        assert not survived_file.exists()

        wait_for_rendered_text(child, captured, needle="Interrupted", timeout=10)
        # Wait for the server-settled turn/completed(interrupted) hint before
        # quitting so a buggy follow-up model request is not cut off by exit.
        wait_for_rendered_text(
            child, captured, needle="Or /retry to resume.", timeout=10
        )
        send_ctrl_c_until_quit_confirmation(child, captured, timeout=5)
        child.expect(pexpect.EOF, timeout=10)

    assert server.active_handler_count == 0, (
        f"Mock server still had {server.active_handler_count} active handler(s) after stop"
    )
    assert server.received_request_count == 1, (
        "Expected 1 received model request after Esc interrupt, "
        f"got {server.received_request_count}"
    )
    assert len(server.requests) == 1, (
        f"Expected 1 model request after Esc interrupt, got {len(server.requests)}"
    )
    _assert_target_runtime_session(vibe_home)
