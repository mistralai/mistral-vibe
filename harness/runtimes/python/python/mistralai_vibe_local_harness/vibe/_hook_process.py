"""Subprocess execution for foreign-command hooks."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
import contextlib
from dataclasses import dataclass, field
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

from mistralai_vibe_local_harness.vibe._posix_spawn import (
    PosixSpawnBackpressureError,
    mark_posix_spawn_refused,
    posix_shell_executable,
    posix_spawn_usable,
    run_posix_shell_command,
)
from mistralai_vibe_local_harness.vibe._processes._backend import TerminalBackendError
from mistralai_vibe_local_harness.vibe._processes._windows import WindowsTerminalBackend
from mistralai_vibe_local_harness.vibe._sandbox_helper import kill

DEFAULT_HOOK_TIMEOUT_S = 60.0
_MAX_HOOK_OUTPUT_BYTES = 1_000_000

__all__ = [
    "DEFAULT_HOOK_TIMEOUT_S",
    "SESSION_HOOK_PROCESS",
    "HookCommandError",
    "HookProcess",
    "HookProcessResolver",
    "HostHookResult",
    "execution_reason",
    "resolve_process",
    "run_hook_command",
    "run_host_hook_command",
]


@dataclass(frozen=True, slots=True)
class HookProcess:
    """Where a hook command runs and what it adds to the host environment.

    ``cwd`` defaults to the session's workspace. A hook shipped by a plugin runs in the
    plugin's own directory instead, with variables naming its files.
    """

    cwd: Path | None = None
    env: Mapping[str, str] = field(default_factory=dict[str, str])


# Picks the process for one run, from the session the hook runs in. A plugin hook needs
# it: the plugin files and data directory it runs against belong to that session.
type HookProcessResolver = Callable[[Any], HookProcess]

SESSION_HOOK_PROCESS = HookProcess()


@dataclass(frozen=True, slots=True)
class HostHookResult:
    """What a hook the Host fires outside a turn printed, or why it failed."""

    stdout: str = ""
    failure: str | None = None


class HookCommandError(RuntimeError):
    """A hook command failed to start, timed out, or exited with a non-zero code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _find_exception[T](error: BaseException, exception_type: type[T]) -> T | None:
    if isinstance(error, exception_type):
        return error
    if isinstance(error, BaseExceptionGroup):
        for inner in error.exceptions:
            if (found := _find_exception(inner, exception_type)) is not None:
                return found
    return None


def _hook_command_error(error: BaseException) -> HookCommandError | None:
    if _find_exception(error, TimeoutError) is not None:
        return HookCommandError("timed out")
    backpressure = _find_exception(error, PosixSpawnBackpressureError)
    if backpressure is not None:
        return HookCommandError(f"spawn executor is saturated: {backpressure}")
    os_error = _find_exception(error, OSError)
    if os_error is not None:
        return HookCommandError(f"failed to start: {os_error}")
    return None


def execution_reason(error: Exception) -> str:
    if isinstance(error, HookCommandError):
        return error.reason
    return f"hook failed: {error}"


def resolve_process(
    process: HookProcess | HookProcessResolver, resolver_context: Any
) -> HookProcess:
    return process(resolver_context) if callable(process) else process


async def _read_capped(reader: asyncio.StreamReader | None, limit: int) -> bytes:
    if reader is None:
        return b""
    chunks: list[bytes] = []
    size = 0
    while chunk := await reader.read(65536):
        remaining = limit - size
        if remaining > 0:
            chunks.append(chunk[:remaining])
            size += min(len(chunk), remaining)
    return b"".join(chunks)


async def _feed_stdin_and_wait(
    process: asyncio.subprocess.Process, stdin: bytes
) -> None:
    writer = process.stdin
    if writer is not None:
        with contextlib.suppress(ConnectionResetError, BrokenPipeError, OSError):
            writer.write(stdin)
            await writer.drain()
        with contextlib.suppress(ConnectionResetError, BrokenPipeError, OSError):
            writer.close()
    await process.wait()


async def _spawn_hook_command(
    command: str,
    *,
    default_cwd: Path,
    hook_process: HookProcess,
    command_environment: str | None = None,
    shell: str | None = None,
    shell_env: Mapping[str, str] | None = None,
    base_env: Callable[[], Mapping[str, str]],
) -> asyncio.subprocess.Process:
    pipe = asyncio.subprocess.PIPE
    cwd = str(hook_process.cwd or default_cwd)
    # A hook starts from the host environment (``base_env``), not ``shell_env``.
    # Read off the event loop: base_env may read $VIBE_HOME/.env, and a hung
    # mount there must stall only this hook, not every connection.
    base = await asyncio.to_thread(base_env)
    env = {**base, **hook_process.env}
    # A hook talks through pipes. On Windows, a shell started without this flag
    # can get a console of its own, which the default terminal (Windows
    # Terminal) shows as a window for each hook run. 0 elsewhere.
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    match command_environment:
        case "git_bash" | "powershell" if sys.platform == "win32":
            backend = WindowsTerminalBackend(command_environment)
            resolved = backend.resolve_shell(shell, {**base, **dict(shell_env or {})})
            return await asyncio.create_subprocess_exec(
                *backend.command_argv(resolved, command, interactive=False),
                stdin=pipe,
                stdout=pipe,
                stderr=pipe,
                cwd=cwd,
                env=env,
                creationflags=creationflags,
            )
        case _:
            return await asyncio.create_subprocess_shell(
                command,
                stdin=pipe,
                stdout=pipe,
                stderr=pipe,
                cwd=cwd,
                env=env,
                start_new_session=True,
                creationflags=creationflags,
            )


async def _run_posix_hook_command(
    command: str,
    *,
    default_cwd: Path,
    timeout_s: float,
    stdin: bytes,
    hook_process: HookProcess,
    base_env: Callable[[], Mapping[str, str]],
) -> str:
    cwd = str(hook_process.cwd or default_cwd)
    try:
        result = await run_posix_shell_command(
            command,
            cwd=cwd,
            timeout_s=timeout_s,
            stdin=stdin,
            extra_env=hook_process.env,
            base_env=base_env,
            max_output_bytes=_MAX_HOOK_OUTPUT_BYTES,
            allow_linux_syscall_fallback=False,
        )
    except (ExceptionGroup, PosixSpawnBackpressureError, OSError) as error:
        hook_error = _hook_command_error(error)
        if hook_error is None:
            raise
        raise hook_error from None
    if result.returncode != 0:
        reason = (
            result.stderr.decode("utf-8", errors="replace").strip()
            or result.stdout.decode("utf-8", errors="replace").strip()
            or f"exited with code {result.returncode}"
        )
        raise HookCommandError(reason)
    return result.stdout.decode("utf-8", errors="replace")


async def run_hook_command(
    command: str,
    *,
    default_cwd: Path,
    timeout_s: float,
    stdin: bytes,
    hook_process: HookProcess = SESSION_HOOK_PROCESS,
    command_environment: str | None = None,
    shell: str | None = None,
    shell_env: Mapping[str, str] | None = None,
    base_env: Callable[[], Mapping[str, str]],
) -> str:
    """Spawn ``command`` with ``stdin``; return stdout text or raise HookCommandError.

    ``base_env`` is the environment the hook starts from, read at each run
    (``LocalRuntimeAdapterConfig.base_env``).
    """
    if not command.strip():
        raise HookCommandError("hook command is empty")
    if sys.platform != "win32" and posix_spawn_usable(posix_shell_executable()):
        try:
            return await _run_posix_hook_command(
                command,
                default_cwd=default_cwd,
                timeout_s=timeout_s,
                stdin=stdin,
                hook_process=hook_process,
                base_env=base_env,
            )
        except NotImplementedError as error:
            mark_posix_spawn_refused(error)
    try:
        process = await _spawn_hook_command(
            command,
            default_cwd=default_cwd,
            hook_process=hook_process,
            command_environment=command_environment,
            shell=shell,
            shell_env=shell_env or {},
            base_env=base_env,
        )
    except (OSError, TerminalBackendError) as error:
        raise HookCommandError(f"failed to start: {error}") from None
    try:
        stdout_bytes, stderr_bytes, _ = await asyncio.wait_for(
            asyncio.gather(
                _read_capped(process.stdout, _MAX_HOOK_OUTPUT_BYTES),
                _read_capped(process.stderr, _MAX_HOOK_OUTPUT_BYTES),
                _feed_stdin_and_wait(process, stdin),
            ),
            timeout=timeout_s,
        )
    except TimeoutError:
        raise HookCommandError("timed out") from None
    finally:
        await kill(process)
    if process.returncode != 0:
        reason = (
            stderr_bytes.decode("utf-8", errors="replace").strip()
            or stdout_bytes.decode("utf-8", errors="replace").strip()
            or f"exited with code {process.returncode}"
        )
        raise HookCommandError(reason)
    return stdout_bytes.decode("utf-8", errors="replace")


async def run_host_hook_command(
    command: str,
    *,
    default_cwd: Path,
    payload: Mapping[str, Any],
    timeout_s: float = DEFAULT_HOOK_TIMEOUT_S,
    process: HookProcess = SESSION_HOOK_PROCESS,
    command_environment: str | None = None,
    shell: str | None = None,
    shell_env: Mapping[str, str] | None = None,
    base_env: Callable[[], Mapping[str, str]],
) -> HostHookResult:
    try:
        stdin = json.dumps(dict(payload)).encode("utf-8")
        stdout = await run_hook_command(
            command,
            default_cwd=default_cwd,
            timeout_s=timeout_s,
            stdin=stdin,
            hook_process=process,
            command_environment=command_environment,
            shell=shell,
            shell_env=shell_env,
            base_env=base_env,
        )
    except Exception as error:
        return HostHookResult(failure=execution_reason(error))
    return HostHookResult(stdout=stdout)
