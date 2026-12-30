"""Running a command hook's command: a subprocess fed the hook's JSON on stdin.

The app server's copy of the local runtime's hook process, for the hooks it runs
itself: a target Session's turn hooks and the Host's lifecycle hooks. The local
runtime keeps its own copy, which its Sessions' turn hooks use.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Mapping
import contextlib
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from typing import Any, Protocol

from vibe.utils._posix_spawn import (
    PosixSpawnBackpressureError,
    mark_posix_spawn_refused,
    posix_shell_executable,
    posix_spawn_usable,
    run_posix_shell_command,
)

DEFAULT_HOOK_TIMEOUT_S = 60.0
_MAX_HOOK_OUTPUT_BYTES = 1_000_000
_OUTPUT_DRAIN_SECONDS = 2.0

_POWERSHELL_SHELLS = ("pwsh.exe", "powershell.exe")
# Windows PowerShell writes redirected output and decodes native command output in
# the console's OEM code page, and pipes text to native commands as ASCII. The
# output is decoded as UTF-8, so switch both directions before the command.
_POWERSHELL_UTF8_PRELUDE = (
    "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
    "$OutputEncoding = [Console]::OutputEncoding; "
)


class HookProcessLike(Protocol):
    """Where a hook command runs and what it adds to the host environment."""

    @property
    def cwd(self) -> Path | None: ...

    @property
    def env(self) -> Mapping[str, str]: ...


@dataclass(frozen=True, slots=True)
class HookProcess:
    """``cwd`` defaults to the session's workspace. A hook shipped by a plugin runs in
    the plugin's own directory instead, with variables naming its files.
    """

    cwd: Path | None = None
    env: Mapping[str, str] = field(default_factory=dict[str, str])


# Picks the process for one run, from the session the hook runs in. A plugin hook
# needs it: the plugin files and data directory it runs against belong to that
# session.
type HookProcessResolver = Callable[[Any], HookProcessLike]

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
    process: HookProcessLike | HookProcessResolver, resolver_context: Any
) -> HookProcessLike:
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


def _windows_env(env: Mapping[str, str], name: str) -> str | None:
    folded = name.casefold()
    return next((value for key, value in env.items() if key.casefold() == folded), None)


def _path_matches(name: str, search_path: str) -> Iterator[str]:
    """Yield each ``name`` found in the absolute folders of ``search_path``.

    Joined to a folder, a bare name makes ``shutil.which`` check only that folder,
    never the current one; ``PATHEXT`` still applies.
    """
    for entry in search_path.split(os.pathsep):
        folder = entry.strip('"')
        # Not ``os.path.isabs``: on Windows a folder with a root but no drive is on
        # this process's current drive.
        if Path(folder).is_absolute() and (
            found := shutil.which(os.path.join(folder, name))
        ):
            yield found


def _find_on_path(name: str, env: Mapping[str, str]) -> str | None:
    return next(_path_matches(name, _windows_env(env, "PATH") or ""), None)


def _find_git_bash(env: Mapping[str, str]) -> str | None:
    search_path = _windows_env(env, "PATH") or ""
    # Scan each entry: the WSL launcher often comes first, and a Git Bash after it
    # must win.
    for candidate in _path_matches("bash.exe", search_path):
        normalized = candidate.replace("\\", "/").lower()
        if (
            "/system32/bash.exe" not in normalized
            and "/windowsapps/bash.exe" not in normalized
        ):
            return candidate
    git = _find_on_path("git.exe", env)
    if git is not None:
        git_root = Path(git).parent.parent
        for relative in ("bin/bash.exe", "usr/bin/bash.exe"):
            candidate = git_root / relative
            if candidate.is_file():
                return str(candidate)
    for variable in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        root = _windows_env(env, variable)
        if root is None:
            continue
        for relative in ("Git/bin/bash.exe", "Programs/Git/bin/bash.exe"):
            candidate = Path(root) / relative
            if candidate.is_file():
                return str(candidate)
    return None


def _shell_family(path: str) -> str:
    name = Path(path).name.casefold()
    if name in {"bash", "bash.exe"}:
        return "git_bash"
    if name in {"pwsh", "pwsh.exe", "powershell", "powershell.exe"}:
        return "powershell"
    return "unknown"


def _windows_shell(
    command_environment: str, configured: str | None, env: Mapping[str, str]
) -> str:
    """The shell that runs a hook on Windows: the configured one, else the first
    one installed of ``command_environment``'s family.
    """
    if configured is not None:
        expanded = Path(configured).expanduser()
        path_like = (
            os.sep in configured
            or (os.altsep is not None and os.altsep in configured)
            or ":" in configured
        )
        if path_like:
            resolved = str(expanded) if expanded.is_file() else None
        else:
            resolved = _find_on_path(configured, env)
        if resolved is None or _shell_family(resolved) != command_environment:
            raise HookCommandError(
                "failed to start: configured shell is missing or has the wrong family"
            )
        return resolved
    if command_environment == "git_bash":
        if resolved := _find_git_bash(env):
            return resolved
        raise HookCommandError(
            "failed to start: no Git Bash shell found on PATH, next to git.exe or in"
            " the standard Git for Windows install folders; install Git for Windows"
            " or set `shell` under `[tools.git_bash]` in config.toml"
        )
    for candidate in _POWERSHELL_SHELLS:
        if resolved := _find_on_path(candidate, env):
            return resolved
    raise HookCommandError("failed to start: no PowerShell shell found")


def _windows_argv(command_environment: str, shell: str, command: str) -> list[str]:
    """The argv that runs ``command`` once in ``shell``.

    PowerShell bypasses the execution policy so ``.ps1`` command shims such as
    ``npm.ps1`` run, and fails on a prompt instead of waiting for input that never
    comes.
    """
    if command_environment == "git_bash":
        return [shell, "-c", command]
    return [
        shell,
        "-NoLogo",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        _POWERSHELL_UTF8_PRELUDE + command,
    ]


async def _spawn_hook_command(
    command: str,
    *,
    default_cwd: Path,
    hook_process: HookProcessLike,
    command_environment: str | None,
    shell: str | None,
    shell_env: Mapping[str, str],
    base_env: Callable[[], Mapping[str, str]],
) -> asyncio.subprocess.Process:
    pipe = asyncio.subprocess.PIPE
    cwd = str(hook_process.cwd or default_cwd)
    # A hook starts from the host environment (``base_env``), not ``shell_env``.
    # Read off the event loop: base_env may read $VIBE_HOME/.env, and a hung mount
    # there must stall only this hook, not every connection.
    base = await asyncio.to_thread(base_env)
    env = {**base, **hook_process.env}
    # A hook talks through pipes. On Windows, a shell started without this flag can
    # get a console of its own, which the default terminal (Windows Terminal) shows
    # as a window for each hook run. 0 elsewhere.
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    match command_environment:
        case "git_bash" | "powershell" if sys.platform == "win32":
            resolved = _windows_shell(command_environment, shell, {**base, **shell_env})
            return await asyncio.create_subprocess_exec(
                *_windows_argv(command_environment, resolved, command),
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


async def _kill(process: asyncio.subprocess.Process) -> None:
    """Kill the process and its group, tolerating one that already exited.

    On POSIX the group is killed even once the process has exited: what it started
    with ``&`` stays in the group and must not outlive the hook. The process is only
    terminated directly when its group could not be killed.
    """
    if process.returncode is not None:
        if sys.platform != "win32":
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(process.pid, signal.SIGKILL)
        return
    if sys.platform == "win32":
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/F",
                "/T",
                "/PID",
                str(process.pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await killer.wait()
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            process.terminate()
    else:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                process.terminate()
    with contextlib.suppress(
        ProcessLookupError, PermissionError, OSError, TimeoutError
    ):
        await asyncio.wait_for(process.wait(), timeout=_OUTPUT_DRAIN_SECONDS)


async def _run_posix_hook_command(
    command: str,
    *,
    default_cwd: Path,
    timeout_s: float,
    stdin: bytes,
    hook_process: HookProcessLike,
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
            allow_linux_syscall_fallback=True,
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
    hook_process: HookProcessLike = SESSION_HOOK_PROCESS,
    command_environment: str | None = None,
    shell: str | None = None,
    shell_env: Mapping[str, str] | None = None,
    base_env: Callable[[], Mapping[str, str]],
) -> str:
    """Spawn ``command`` with ``stdin``; return its stdout, or raise
    :class:`HookCommandError`.

    ``base_env`` is the environment the hook starts from, read at each run.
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
    except OSError as error:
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
        await _kill(process)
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
    process: HookProcessLike = SESSION_HOOK_PROCESS,
    command_environment: str | None = None,
    shell: str | None = None,
    shell_env: Mapping[str, str] | None = None,
    base_env: Callable[[], Mapping[str, str]],
) -> HostHookResult:
    """Run a hook the Host fires outside a turn, such as ``notification``."""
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
