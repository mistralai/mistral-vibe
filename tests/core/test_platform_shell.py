from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat
import sys

import pytest

from vibe.utils.platform import (
    WindowsShellKind,
    get_windows_bash_path,
    resolve_windows_shell,
)
from vibe.utils.session_environment import SessionEnvironment, using_session_environment


def _hide_standard_git_installs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ProgramFiles", raising=False)
    monkeypatch.delenv("ProgramFiles(x86)", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)


def test_get_windows_bash_path_returns_none_off_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    assert get_windows_bash_path() is None


def test_get_windows_bash_path_prefers_path_bash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("PATH", "C:\\tools")
    monkeypatch.setattr(
        "vibe.utils.platform.shutil.which",
        lambda name, path=None: "C:\\tools\\bash.exe" if name == "bash" else None,
    )
    assert get_windows_bash_path() == "C:\\tools\\bash.exe"


def test_get_windows_bash_path_ignores_wsl_launcher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    _hide_standard_git_installs(monkeypatch)
    monkeypatch.setenv("SystemRoot", "C:\\Windows")
    monkeypatch.setenv("PATH", "C:\\Windows\\System32")
    # Only the WSL stub is on PATH and no git is found -> no usable bash.
    monkeypatch.setattr(
        "vibe.utils.platform.shutil.which",
        lambda name, path=None: (
            "C:\\Windows\\System32\\bash.exe" if name == "bash" else None
        ),
    )
    assert get_windows_bash_path() is None


def test_get_windows_bash_path_ignores_windowsapps_wsl_launcher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    _hide_standard_git_installs(monkeypatch)
    monkeypatch.setenv("PATH", "C:\\Users\\me\\AppData\\Local\\Microsoft\\WindowsApps")
    monkeypatch.setattr(
        "vibe.utils.platform.shutil.which",
        lambda name, path=None: (
            "C:\\Users\\me\\AppData\\Local\\Microsoft\\WindowsApps\\bash.exe"
            if name == "bash"
            else None
        ),
    )
    assert get_windows_bash_path() is None


def test_get_windows_bash_path_scans_past_wsl_launcher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        "vibe.utils.platform.os.get_exec_path",
        lambda: [
            "C:\\Windows\\System32",
            "C:\\Users\\me\\AppData\\Local\\Microsoft\\WindowsApps",
            "C:\\Program Files\\Git\\bin",
        ],
    )

    def fake_which(name: str, path: str | None = None) -> str | None:
        if name != "bash":
            return None
        if path == "C:\\Windows\\System32":
            return "C:\\Windows\\System32\\bash.exe"
        if path == "C:\\Users\\me\\AppData\\Local\\Microsoft\\WindowsApps":
            return "C:\\Users\\me\\AppData\\Local\\Microsoft\\WindowsApps\\bash.exe"
        if path == "C:\\Program Files\\Git\\bin":
            return "C:\\Program Files\\Git\\bin\\bash.exe"
        return None

    monkeypatch.setattr("vibe.utils.platform.shutil.which", fake_which)
    assert get_windows_bash_path() == "C:\\Program Files\\Git\\bin\\bash.exe"


def test_resolve_windows_shell_falls_back_to_cmd(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    _hide_standard_git_installs(monkeypatch)
    monkeypatch.setenv("COMSPEC", "C:\\Windows\\System32\\cmd.exe")
    monkeypatch.setattr(
        "vibe.utils.platform.shutil.which", lambda name, path=None: None
    )
    shell = resolve_windows_shell()
    assert shell.kind is WindowsShellKind.CMD
    assert shell.executable == "C:\\Windows\\System32\\cmd.exe"


def test_resolve_windows_shell_ignores_non_cmd_comspec(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    _hide_standard_git_installs(monkeypatch)
    monkeypatch.setenv(
        "COMSPEC", "C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"
    )
    monkeypatch.setenv("SystemRoot", "C:\\Windows")
    monkeypatch.setattr(
        "vibe.utils.platform.shutil.which", lambda name, path=None: None
    )

    shell = resolve_windows_shell()

    assert shell.kind is WindowsShellKind.CMD
    assert shell.executable == "C:\\Windows\\System32\\cmd.exe"


def test_resolve_windows_shell_auto_detects_bash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("PATH", "C:\\tools")
    monkeypatch.setattr(
        "vibe.utils.platform.shutil.which",
        lambda name, path=None: "C:\\tools\\bash.exe" if name == "bash" else None,
    )
    shell = resolve_windows_shell()
    assert shell.kind is WindowsShellKind.BASH
    assert shell.executable == "C:\\tools\\bash.exe"


def test_resolve_windows_shell_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    _hide_standard_git_installs(monkeypatch)
    scans = 0

    def counting_which(name: str, path: str | None = None) -> str | None:
        nonlocal scans
        scans += 1
        return None

    monkeypatch.setattr("vibe.utils.platform.shutil.which", counting_which)

    first = resolve_windows_shell()
    after_first = scans
    second = resolve_windows_shell()

    assert second is first
    assert scans == after_first


def _executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _which(
    cmd: str, mode: int = os.F_OK | os.X_OK, path: str | None = None
) -> str | None:
    """``shutil.which`` without its Windows branch, which ``sys.platform``
    selects at each call and needs Windows' own API.
    """
    search = os.environ.get("PATH", os.defpath) if path is None else path
    for folder in search.split(os.pathsep):
        candidate = os.path.join(folder, cmd)
        if os.path.isfile(candidate) and os.access(candidate, mode):
            return candidate
    return None


def _windows_with_process_path(
    monkeypatch: pytest.MonkeyPatch, process_path: Path
) -> None:
    """Windows, whose process ``PATH`` is ``process_path``, without the
    standard Git for Windows installs or a configured git.
    """
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(shutil, "which", _which)
    _hide_standard_git_installs(monkeypatch)
    monkeypatch.delenv("GIT_PYTHON_GIT_EXECUTABLE", raising=False)
    monkeypatch.setenv("PATHEXT", ".EXE")
    monkeypatch.setenv("PATH", str(process_path))


def _client(path: Path) -> SessionEnvironment:
    return SessionEnvironment.from_client({"PATH": str(path)})


@pytest.mark.skipif(sys.platform == "win32", reason="Windows simulated on POSIX")
def test_a_client_session_bash_comes_from_its_path_not_the_process_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A ``bash`` on the process's ``PATH``; one client whose
        ``PATH`` has another, one whose ``PATH`` has none.
    *Do*: Look up the Git Bash and resolve the Windows shell for each.
    *Assert*: Each client gets what its own ``PATH`` finds, the second cmd;
        the process keeps its own.
    """
    process_bash = _executable(tmp_path / "process" / "bash")
    client_bash = _executable(tmp_path / "client" / "bash")
    _windows_with_process_path(monkeypatch, process_bash.parent)
    monkeypatch.setenv("SystemRoot", "C:\\Windows")
    monkeypatch.delenv("COMSPEC", raising=False)

    with using_session_environment(_client(client_bash.parent)):
        assert get_windows_bash_path() == str(client_bash)
        assert resolve_windows_shell().executable == str(client_bash)
    with using_session_environment(_client(tmp_path / "empty")):
        assert get_windows_bash_path() is None
        assert resolve_windows_shell().kind is WindowsShellKind.CMD
    assert resolve_windows_shell().executable == str(process_bash)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows simulated on POSIX")
def test_a_client_session_bash_beside_git_is_the_one_beside_its_own_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Git for Windows layouts (``cmd\\git.exe``, ``bin\\bash.exe``)
        on the process's ``PATH`` and on a client's, no bare ``bash``.
    *Do*: Look up the Git Bash for that client's session.
    *Assert*: The bash beside the client's ``git.exe``.
    """
    process_git = _executable(tmp_path / "process-git" / "cmd" / "git.exe")
    _executable(tmp_path / "process-git" / "bin" / "bash.exe")
    client_git = _executable(tmp_path / "client-git" / "cmd" / "git.exe")
    client_bash = _executable(tmp_path / "client-git" / "bin" / "bash.exe")
    _windows_with_process_path(monkeypatch, process_git.parent)

    with using_session_environment(_client(client_git.parent)):
        assert get_windows_bash_path() == str(client_bash.resolve())


@pytest.mark.skipif(sys.platform == "win32", reason="Windows simulated on POSIX")
def test_a_project_git_is_never_reused_from_a_shell_resolved_elsewhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A Git for Windows layout inside a project, on the ``PATH``
        of two clients: one working elsewhere, one in that project.
    *Do*: Resolve the Windows shell for the first, then the second.
    *Assert*: The first gets the bash beside that git; the second, whose
        project it is, gets cmd: a project's own git is never trusted, even
        when a session with the same ``PATH`` resolved it first.
    """
    project = tmp_path / "project"
    git = _executable(project / "cmd" / "git.exe")
    bash = _executable(project / "bin" / "bash.exe")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _windows_with_process_path(monkeypatch, tmp_path / "empty")
    monkeypatch.setenv("SystemRoot", "C:\\Windows")
    monkeypatch.delenv("COMSPEC", raising=False)
    variables = {"PATH": str(git.parent)}

    with using_session_environment(
        SessionEnvironment.from_client(variables, cwd=elsewhere)
    ):
        assert resolve_windows_shell().executable == str(bash.resolve())
    with using_session_environment(
        SessionEnvironment.from_client(variables, cwd=project)
    ):
        assert resolve_windows_shell().kind is WindowsShellKind.CMD


@pytest.mark.skipif(sys.platform == "win32", reason="Windows simulated on POSIX")
def test_a_client_session_powershell_comes_from_its_path_not_the_process_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: ``pwsh.exe`` on the process's ``PATH`` only.
    *Do*: Resolve PowerShell for a client session, then for one whose
        ``PATH`` has its own.
    *Assert*: The first finds none, the second its own.
    """
    from vibe.core.tools.builtins.managed_shell._windows import resolve_powershell_shell
    from vibe.core.tools.builtins.managed_shell.backend import ManagedShellBackendError

    process_pwsh = _executable(tmp_path / "process" / "pwsh.exe")
    client_pwsh = _executable(tmp_path / "client" / "pwsh.exe")
    _windows_with_process_path(monkeypatch, process_pwsh.parent)

    with using_session_environment(_client(tmp_path / "empty")):
        with pytest.raises(ManagedShellBackendError):
            resolve_powershell_shell(None, None)
    with using_session_environment(_client(client_pwsh.parent)):
        assert resolve_powershell_shell(None, None) == str(client_pwsh)
    assert resolve_powershell_shell(None, None) == str(process_pwsh)
