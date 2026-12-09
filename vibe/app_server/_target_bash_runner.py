"""Private async foreground ``bash`` runner for target runtime Sessions.

Runs host shell commands directly on the event loop without occupying a worker
thread while waiting, keeping ``sandbox_helpers`` shell resolution, workspace
validation, timeout, output bounds, and result formatting while reusing the
private POSIX process-group and Windows Job Object lifecycle helpers.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import os
from pathlib import Path
import shlex
import tempfile
from typing import IO, Protocol

from mistralai.vibe.harness.sandbox_helpers import (
    DEFAULT_BASH_TIMEOUT_SECONDS,
    MAX_BASH_OUTPUT_BYTES,
)
from mistralai.vibe.harness.sandbox_helpers.results import (
    SandboxToolError,
    SandboxToolResponse,
    build_bash_tool_response,
    build_sandbox_tool_failure,
    build_sandbox_tool_response,
)
from mistralai.vibe.harness.sandbox_helpers.shell import (
    WindowsCommandShell,
    resolve_command_shell,
    windows_command_args,
)
from mistralai.vibe.harness.sandbox_helpers.workspace import get_trusted_workspace

from vibe.core.utils._posix_process_group import (
    PosixProcessGroup,
    spawn_posix_process_group,
)
from vibe.core.utils._windows_job_process import spawn_in_windows_job
from vibe.utils.platform import is_windows

_TERM_GRACE_SECONDS = 0.5
_KILL_GRACE_SECONDS = 1.0

_WINDOWS_SHELLS: dict[str, WindowsCommandShell | None] = {
    "unix": None,
    "git_bash": "git_bash",
    "powershell": "powershell",
}


class _ManagedProcess(Protocol):
    @property
    def returncode(self) -> int | None: ...
    async def wait(self) -> int | None: ...
    async def terminate(self, *, timeout_seconds: float) -> bool: ...
    def close(self) -> bool: ...
    def release_on_exit(self) -> bool: ...


async def run_target_bash(request: Mapping[str, object]) -> SandboxToolResponse:
    """Run a target Session foreground ``bash`` request asynchronously."""
    try:
        workspace = get_trusted_workspace(request)
        command = request.get("command")
        if not isinstance(command, str):
            raise ValueError("command must be a string")
        timeout = request.get("timeout_seconds", DEFAULT_BASH_TIMEOUT_SECONDS)
        if not isinstance(timeout, int) or isinstance(timeout, bool) or timeout < 1:
            raise ValueError("timeout_seconds must be a positive integer")
        command_spec = _in_command_shell(
            command, request.get("command_environment", "unix")
        )

        with (
            tempfile.TemporaryFile() as stdout_file,
            tempfile.TemporaryFile() as stderr_file,
        ):
            managed = await _spawn_managed(
                command_spec, cwd=workspace, stdout=stdout_file, stderr=stderr_file
            )
            ordinary_exit = False
            released = False
            try:
                timed_out = False
                try:
                    await asyncio.wait_for(managed.wait(), timeout=timeout)
                    ordinary_exit = True
                except TimeoutError:
                    timed_out = True
                    if await _stop_uninterruptibly(managed, force=True):
                        raise asyncio.CancelledError from None
                except BaseException:
                    await _stop_uninterruptibly(managed)
                    raise
                if ordinary_exit:
                    managed.release_on_exit()
                    released = True
                stdout, stdout_truncated = _read_start_and_end(stdout_file)
                stderr, stderr_truncated = _read_start_and_end(stderr_file)
                returncode = (
                    managed.returncode if managed.returncode is not None else -1
                )
            finally:
                if ordinary_exit:
                    if not released:
                        managed.release_on_exit()
                else:
                    managed.close()
    except SandboxToolError as error:
        return build_sandbox_tool_response(
            failure=build_sandbox_tool_failure(
                error.code, error.message, details=error.details
            )
        )

    return build_bash_tool_response(
        command=command,
        stdout=stdout,
        stderr=stderr,
        returncode=returncode,
        was_truncated=stdout_truncated or stderr_truncated,
        timed_out=timed_out,
        timeout_seconds=timeout,
    )


async def _spawn_managed(
    command_spec: str | list[str], *, cwd: Path, stdout: IO[bytes], stderr: IO[bytes]
) -> _ManagedProcess:
    spawn_task = asyncio.create_task(
        _start_managed_process(command_spec, cwd=cwd, stdout=stdout, stderr=stderr)
    )
    try:
        return await asyncio.shield(spawn_task)
    except asyncio.CancelledError:
        if spawn_task.cancelled():
            raise
        try:
            managed, _ = await _await_task_uninterruptibly(spawn_task)
        except BaseException:
            raise asyncio.CancelledError from None
        try:
            await _stop_uninterruptibly(managed)
        finally:
            managed.close()
        raise


async def _start_managed_process(
    command_spec: str | list[str], *, cwd: Path, stdout: IO[bytes], stderr: IO[bytes]
) -> _ManagedProcess:
    if is_windows():
        argv = command_spec if isinstance(command_spec, list) else [command_spec]
        try:
            return await spawn_in_windows_job(
                argv,
                cwd=cwd,
                stdout=stdout,
                stderr=stderr,
                cleanup_timeout_seconds=_KILL_GRACE_SECONDS,
            )
        except FileNotFoundError as error:
            raise SandboxToolError("shell_not_found", str(error)) from error
    return await spawn_posix_process_group(
        command_spec, cwd=cwd, stdout=stdout, stderr=stderr
    )


async def _stop_uninterruptibly(
    managed: _ManagedProcess, *, force: bool = False
) -> bool:
    """Finish bounded stop cleanup even if further cancellations arrive."""
    stop_task = asyncio.create_task(
        managed.terminate(
            timeout_seconds=_KILL_GRACE_SECONDS,
            term_grace_seconds=_TERM_GRACE_SECONDS,
            force=force,
        )
        if isinstance(managed, PosixProcessGroup)
        else managed.terminate(timeout_seconds=_KILL_GRACE_SECONDS)
    )
    inner_cancelled = False
    try:
        stopped, cancelled = await _await_task_uninterruptibly(stop_task)
    except asyncio.CancelledError:
        stopped, cancelled, inner_cancelled = False, True, True
    if not stopped and isinstance(managed, PosixProcessGroup) and not managed.is_reaped:
        fallback_task = asyncio.create_task(
            managed.terminate(timeout_seconds=_KILL_GRACE_SECONDS, force=True)
        )
        _, fallback_cancelled = await _await_task_uninterruptibly(fallback_task)
        cancelled = cancelled or fallback_cancelled
    if inner_cancelled:
        raise asyncio.CancelledError
    return cancelled


async def _await_task_uninterruptibly[T](task: asyncio.Task[T]) -> tuple[T, bool]:
    cancelled = False
    while True:
        try:
            return await asyncio.shield(task), cancelled
        except asyncio.CancelledError:
            if task.cancelled():
                raise
            cancelled = True


def _in_command_shell(command: str, command_environment: object) -> str | list[str]:
    if (
        not isinstance(command_environment, str)
        or command_environment not in _WINDOWS_SHELLS
    ):
        raise ValueError("command_environment must be unix, git_bash, or powershell")
    if is_windows():
        try:
            return windows_command_args(command, _WINDOWS_SHELLS[command_environment])
        except FileNotFoundError as error:
            raise SandboxToolError("shell_not_found", str(error)) from error
    return f"exec {shlex.quote(resolve_command_shell())} -c {shlex.quote(command)}"


def _read_start_and_end(handle: IO[bytes]) -> tuple[str, bool]:
    handle.flush()
    size = os.fstat(handle.fileno()).st_size
    handle.seek(0)
    if size <= MAX_BASH_OUTPUT_BYTES:
        return handle.read(size).decode("utf-8", errors="replace"), False
    kept = MAX_BASH_OUTPUT_BYTES // 2
    start = handle.read(kept)
    handle.seek(size - kept)
    end = handle.read(kept)
    marker = f"\n[... {size - len(start) - len(end)} bytes omitted ...]\n"
    return (start + marker.encode() + end).decode("utf-8", errors="replace"), True


__all__ = ["run_target_bash"]
