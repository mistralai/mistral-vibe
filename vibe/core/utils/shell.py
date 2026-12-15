from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Literal

from vibe.utils.platform import WindowsShellKind, is_windows, resolve_windows_shell
from vibe.utils.session_environment import fallback_cwd, session_environ

# Lets a command or script tell it was started by Vibe.
VIBE_SESSION_ENV = {"VIBE_SESSION": "1"}

type ManualShellEnvironment = Literal["unix", "git_bash", "cmd"]


def uses_posix_shell() -> bool:
    if not is_windows():
        return True
    return resolve_windows_shell().kind is WindowsShellKind.BASH


def manual_shell_command_environment() -> ManualShellEnvironment:
    """The host shell ``spawn_shell_command`` spawns for a manual `!` command."""
    if not is_windows():
        return "unix"
    shell = resolve_windows_shell()
    if shell.kind is WindowsShellKind.BASH and shell.executable is not None:
        return "git_bash"
    return "cmd"


async def spawn_shell_command(
    command: str, *, cwd: Path | None = None
) -> asyncio.subprocess.Process:
    # Off the event loop: the environment may read $VIBE_HOME/.env, and a hung
    # mount there must stall only this command, not every connection.
    env = await asyncio.to_thread(_shell_environment)
    cwd = cwd or fallback_cwd()
    if is_windows():
        shell = resolve_windows_shell()
        if shell.kind is WindowsShellKind.BASH and shell.executable is not None:
            return await asyncio.create_subprocess_exec(
                shell.executable,
                "-c",
                command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                stdin=asyncio.subprocess.DEVNULL,
                env=env,
                cwd=cwd,
            )
        return await asyncio.create_subprocess_exec(
            shell.executable or "cmd.exe",
            "/d",
            "/c",
            command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.DEVNULL,
            env=env,
            cwd=cwd,
        )

    # Empty input from a pipe whose write end is closed, not /dev/null, which a
    # command may have deleted.
    stdin, writer = os.pipe()
    os.close(writer)
    try:
        return await asyncio.create_subprocess_shell(
            command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=stdin,
            env=env,
            cwd=cwd,
            executable=session_environ().get("SHELL"),
            start_new_session=True,
        )
    finally:
        os.close(stdin)


def _shell_environment() -> dict[str, str]:
    # The session's environment on a shared server, else the process's. No
    # CI=true: tools read it as "running in CI" and change behavior, such as
    # keeping credentials out of the OS keychain. A CI the user set stays.
    env = {
        **session_environ(),
        "NONINTERACTIVE": "1",
        "NO_TTY": "1",
        **VIBE_SESSION_ENV,
    }
    if is_windows():
        return {**env, "GIT_PAGER": "more", "PAGER": "more"}
    # LC_ALL overrides every LC_* category, so a user-set LC_ALL=C (common in
    # CI/containers) would defeat LC_CTYPE below and yield non-UTF-8 output.
    env.pop("LC_ALL", None)
    return {
        **env,
        "TERM": "dumb",
        "DEBIAN_FRONTEND": "noninteractive",
        "GIT_PAGER": "cat",
        "PAGER": "cat",
        "LESS": "-FX",
        "LC_CTYPE": "C.UTF-8",
    }


__all__ = [
    "VIBE_SESSION_ENV",
    "ManualShellEnvironment",
    "manual_shell_command_environment",
    "spawn_shell_command",
    "uses_posix_shell",
]
