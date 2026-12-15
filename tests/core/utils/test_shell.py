from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sys

import pytest

import vibe.core.utils.shell as shell


def test_shell_environment_does_not_invent_locale(monkeypatch) -> None:
    monkeypatch.setattr(shell, "is_windows", lambda: False)
    monkeypatch.delenv("LC_ALL", raising=False)

    environment = shell._shell_environment()

    assert "LC_ALL" not in environment


def test_shell_environment_forces_lc_ctype_and_drops_inherited_lc_all(
    monkeypatch,
) -> None:
    monkeypatch.setattr(shell, "is_windows", lambda: False)
    monkeypatch.setenv("LC_ALL", "C")
    monkeypatch.delenv("LC_CTYPE", raising=False)

    environment = shell._shell_environment()

    assert "LC_ALL" not in environment
    assert environment["LC_CTYPE"] == "C.UTF-8"


def test_shell_environment_preserves_other_user_locale_categories(monkeypatch) -> None:
    monkeypatch.setattr(shell, "is_windows", lambda: False)
    monkeypatch.delenv("LC_ALL", raising=False)
    monkeypatch.setenv("LC_TIME", "fr_FR.UTF-8")
    monkeypatch.setenv("LANG", "fr_FR.UTF-8")

    environment = shell._shell_environment()

    assert environment["LC_TIME"] == "fr_FR.UTF-8"
    assert environment["LANG"] == "fr_FR.UTF-8"
    assert environment["LC_CTYPE"] == "C.UTF-8"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shells only")
@pytest.mark.asyncio
async def test_a_command_sees_it_runs_under_vibe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("VIBE_SESSION", raising=False)

    process = await shell.spawn_shell_command('echo "$VIBE_SESSION"', cwd=tmp_path)
    stdout, _ = await asyncio.wait_for(process.communicate(), timeout=10)

    assert stdout == b"1\n"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shells only")
@pytest.mark.asyncio
async def test_a_command_does_not_see_ci_vibe_did_not_inherit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CI", raising=False)

    process = await shell.spawn_shell_command('echo "${CI-unset}"', cwd=tmp_path)
    stdout, _ = await asyncio.wait_for(process.communicate(), timeout=10)

    assert stdout == b"unset\n"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shells only")
@pytest.mark.asyncio
async def test_a_command_keeps_the_users_own_ci(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CI", "1")

    process = await shell.spawn_shell_command('echo "$CI"', cwd=tmp_path)
    stdout, _ = await asyncio.wait_for(process.communicate(), timeout=10)

    assert stdout == b"1\n"


def test_windows_shell_environment_does_not_set_ci(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shell, "is_windows", lambda: True)
    monkeypatch.delenv("CI", raising=False)

    environment = shell._shell_environment()

    assert "CI" not in environment
    assert environment["NONINTERACTIVE"] == "1"
    assert environment["NO_TTY"] == "1"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shells only")
@pytest.mark.asyncio
async def test_a_command_runs_without_the_null_device(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A null device path that does not exist, as after a command
    deleted ``/dev/null``.
    *Do*: Run a command that reads its standard input.
    *Assert*: It runs, and reads empty input instead of waiting for more.
    """
    # Prepare
    monkeypatch.setattr(os, "devnull", str(tmp_path / "missing-null"))

    # Do
    process = await shell.spawn_shell_command("cat; echo done", cwd=tmp_path)
    stdout, _ = await asyncio.wait_for(process.communicate(), timeout=10)

    # Assert
    assert stdout == b"done\n"
    assert process.returncode == 0


def test_manual_shell_command_environment_matches_host_shell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.utils.platform import WindowsShell, WindowsShellKind

    monkeypatch.setattr(shell, "is_windows", lambda: False)
    assert shell.manual_shell_command_environment() == "unix"

    monkeypatch.setattr(shell, "is_windows", lambda: True)
    monkeypatch.setattr(
        shell,
        "resolve_windows_shell",
        lambda: WindowsShell(
            kind=WindowsShellKind.BASH, executable=r"C:\Program Files\Git\bin\bash.exe"
        ),
    )
    assert shell.manual_shell_command_environment() == "git_bash"

    monkeypatch.setattr(
        shell,
        "resolve_windows_shell",
        lambda: WindowsShell(
            kind=WindowsShellKind.CMD, executable=r"C:\Windows\System32\cmd.exe"
        ),
    )
    assert shell.manual_shell_command_environment() == "cmd"

    monkeypatch.setattr(
        shell,
        "resolve_windows_shell",
        lambda: WindowsShell(kind=WindowsShellKind.BASH, executable=None),
    )
    assert shell.manual_shell_command_environment() == "cmd"
