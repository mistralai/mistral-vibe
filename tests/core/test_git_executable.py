from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import git as git_module
import pytest

import vibe.core.git.repo as repo_module
import vibe.utils.platform as platform_module
from vibe.utils.platform import (
    configure_git_python_executable,
    is_windows,
    resolve_git_executable,
    resolve_ssh_executable,
    session_git_executable,
)
from vibe.utils.session_environment import SessionEnvironment, using_session_environment


def _git_name() -> str:
    return "git.exe" if is_windows() else "git"


def _make_executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return path


@pytest.fixture(autouse=True)
def _clear_git_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GIT_PYTHON_GIT_EXECUTABLE", raising=False)
    monkeypatch.delenv("ProgramFiles", raising=False)
    monkeypatch.delenv("ProgramFiles(x86)", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setattr(platform_module, "_pinned_git_executable", None)
    monkeypatch.setattr(platform_module, "_session_gits", {})
    monkeypatch.setattr(platform_module, "_import_writes", {})


def test_automatic_resolution_skips_project_and_relative_path_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    trusted_bin = tmp_path / "trusted-bin"
    project.mkdir()
    _make_executable(project / _git_name())
    trusted_git = _make_executable(trusted_bin / _git_name())
    monkeypatch.setenv("PATH", os.pathsep.join((".", str(project), str(trusted_bin))))

    assert resolve_git_executable(cwd=project) == str(trusted_git.resolve())


def test_automatic_resolution_fails_soft_when_only_project_git_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _make_executable(project / _git_name())
    monkeypatch.setenv("PATH", str(project))

    assert resolve_git_executable(cwd=project) is None


def test_absolute_override_allows_explicit_portable_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    portable_git = _make_executable(project / "tools" / _git_name())
    monkeypatch.setenv("GIT_PYTHON_GIT_EXECUTABLE", str(portable_git))

    assert resolve_git_executable(cwd=project) == str(portable_git.resolve())


def test_relative_path_override_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("GIT_PYTHON_GIT_EXECUTABLE", f"tools{os.sep}{_git_name()}")
    monkeypatch.setenv("PATH", "")

    assert resolve_git_executable(cwd=project) is None


def test_bare_name_override_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    trusted_git = _make_executable(tmp_path / "trusted-bin" / _git_name())
    project.mkdir()
    monkeypatch.setenv("GIT_PYTHON_GIT_EXECUTABLE", _git_name())
    monkeypatch.setenv("PATH", str(trusted_git.parent))

    assert resolve_git_executable(cwd=project) is None


def test_gitpython_is_pinned_to_resolved_absolute_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    trusted_git = _make_executable(tmp_path / "trusted-bin" / _git_name())
    project.mkdir()
    monkeypatch.setenv("PATH", str(trusted_git.parent))

    assert configure_git_python_executable(cwd=project) == str(trusted_git.resolve())
    assert "GIT_PYTHON_GIT_EXECUTABLE" not in os.environ


def test_pinned_executable_survives_a_later_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trusted_git = _make_executable(tmp_path / "trusted-bin" / _git_name())
    monkeypatch.setenv("PATH", str(trusted_git.parent))
    configure_git_python_executable(cwd=tmp_path / "project")
    monkeypatch.setenv("PATH", "")

    assert configure_git_python_executable(cwd=tmp_path) == str(trusted_git.resolve())


def _env_after_git_python(env: dict[str, str]) -> str:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, sys\n"
            "import vibe.core.git.repo as repo\n"
            "repo._git_python()\n"
            "assert 'git' in sys.modules\n"
            "print(os.environ.get('GIT_PYTHON_GIT_EXECUTABLE', ''))",
        ],
        capture_output=True,
        env=env,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_git_executable_is_not_left_in_the_environment_after_import() -> None:
    env = {k: v for k, v in os.environ.items() if k != "GIT_PYTHON_GIT_EXECUTABLE"}

    assert _env_after_git_python(env) == ""


def test_user_git_executable_override_is_left_untouched_after_import() -> None:
    user_git = resolve_git_executable()
    assert user_git is not None
    env = {**os.environ, "GIT_PYTHON_GIT_EXECUTABLE": user_git}

    assert _env_after_git_python(env) == user_git


def test_gitpython_cache_is_refreshed_after_early_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    trusted_git = _make_executable(tmp_path / "trusted-bin" / _git_name())
    project.mkdir()
    expected = str(trusted_git.resolve())
    refreshed: list[str] = []
    monkeypatch.setenv("GIT_PYTHON_GIT_EXECUTABLE", expected)
    monkeypatch.setattr(git_module.Git, "GIT_PYTHON_GIT_EXECUTABLE", "git")

    def record_refresh(path: str) -> bool:
        refreshed.append(path)
        return True

    monkeypatch.setattr(git_module, "refresh", record_refresh)

    repo_module._git_python()

    assert refreshed == [expected]


def test_standard_per_user_windows_install_works_when_cwd_is_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local_app_data = tmp_path / "AppData" / "Local"
    git = _make_executable(local_app_data / "Programs" / "Git" / "cmd" / "git.exe")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("PATHEXT", ".EXE")
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))

    assert resolve_git_executable(cwd=tmp_path) == str(git.resolve())


def test_system_git_is_trusted_when_cwd_is_filesystem_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trusted_git = _make_executable(tmp_path / "bin" / _git_name())
    monkeypatch.setenv("PATH", str(trusted_git.parent))

    assert resolve_git_executable(cwd=Path(tmp_path.anchor)) == str(
        trusted_git.resolve()
    )


def test_user_local_git_is_trusted_when_cwd_is_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    trusted_git = _make_executable(home / ".local" / "bin" / _git_name())
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    monkeypatch.setenv("PATH", str(trusted_git.parent))

    assert resolve_git_executable(cwd=home) == str(trusted_git.resolve())


def test_git_directly_in_home_is_still_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    _make_executable(home / _git_name())
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    monkeypatch.setenv("PATH", str(home))

    assert resolve_git_executable(cwd=home) is None


def test_unreadable_path_entry_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    trusted_git = _make_executable(tmp_path / "trusted-bin" / _git_name())
    monkeypatch.setenv(
        "PATH",
        os.pathsep.join((str(tmp_path / "disconnected"), str(trusted_git.parent))),
    )
    original_is_file = Path.is_file

    def fake_is_file(self: Path) -> bool:
        if "disconnected" in self.parts:
            raise OSError(5, "Access is denied")
        return original_is_file(self)

    monkeypatch.setattr(Path, "is_file", fake_is_file)

    assert resolve_git_executable(cwd=project) == str(trusted_git.resolve())


@pytest.mark.skipif(is_windows(), reason="symlinks need privileges on Windows")
def test_git_works_after_a_package_upgrade_deletes_the_pinned_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system_git = resolve_git_executable(cwd=tmp_path)
    assert system_git is not None
    project = tmp_path / "project"
    subprocess.run([system_git, "init", "-q", str(project)], check=True)
    cellar = (tmp_path / "Cellar" / "git").resolve()
    old_git = cellar / "2.55.0" / "bin" / "git"
    new_git = cellar / "2.56.0" / "bin" / "git"
    for version in (old_git, new_git):
        version.parent.mkdir(parents=True)
        version.write_text(f'#!/bin/sh\nexec "{system_git}" "$@"\n')
        version.chmod(0o755)
    link = tmp_path / "bin" / "git"
    link.parent.mkdir()
    link.symlink_to(old_git)
    monkeypatch.setenv("PATH", str(link.parent))
    monkeypatch.setattr(
        git_module.Git,
        "GIT_PYTHON_GIT_EXECUTABLE",
        git_module.Git.GIT_PYTHON_GIT_EXECUTABLE,
    )
    repo_module.GitRepo.open(project)
    assert git_module.Git.GIT_PYTHON_GIT_EXECUTABLE == str(old_git)

    # What `brew upgrade` does: repoint the link, then delete the old version.
    link.unlink()
    link.symlink_to(new_git)
    old_git.unlink()

    with repo_module.GitRepo.open(project) as reopened:
        assert reopened.run("rev-parse", "--git-dir") == ".git"
    assert git_module.Git(str(project)).rev_parse("--git-dir") == ".git"


def _client(path: str, cwd: Path, **variables: str) -> SessionEnvironment:
    return SessionEnvironment.from_client({"PATH": path, **variables}, cwd)


def test_session_git_is_the_one_on_the_client_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    process_git = _make_executable(tmp_path / "process-bin" / _git_name())
    client_git = _make_executable(tmp_path / "client-bin" / _git_name())
    monkeypatch.setenv("PATH", str(process_git.parent))

    with using_session_environment(_client(str(client_git.parent), project)):
        assert session_git_executable(cwd=project) == str(client_git.resolve())
    assert session_git_executable(cwd=project) == str(process_git.resolve())


def test_client_without_git_never_gets_the_process_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    process_git = _make_executable(tmp_path / "process-bin" / _git_name())
    monkeypatch.setenv("PATH", str(process_git.parent))
    configure_git_python_executable(cwd=project)

    with using_session_environment(_client(str(tmp_path / "empty-bin"), project)):
        assert session_git_executable(cwd=project) is None


def test_session_git_skips_the_project_and_the_client_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    client_folder = tmp_path / "client-project"
    project.mkdir()
    in_project = _make_executable(project / "bin" / _git_name())
    in_client_folder = _make_executable(client_folder / "bin" / _git_name())
    trusted_git = _make_executable(tmp_path / "trusted-bin" / _git_name())
    monkeypatch.setenv("PATH", "")
    path = os.pathsep.join((".", str(in_project.parent), str(in_client_folder.parent)))

    with using_session_environment(_client(path, client_folder)):
        assert session_git_executable(cwd=project) is None
    with using_session_environment(
        _client(f"{path}{os.pathsep}{trusted_git.parent}", client_folder)
    ):
        assert session_git_executable(cwd=project) == str(trusted_git.resolve())


def test_a_client_override_wins_for_its_own_sessions_under_the_process_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A shared server's launch drops the variable, so a client whose git is
    # off its PATH names it itself; it never reaches another client's sessions.
    project = tmp_path / "project"
    project.mkdir()
    path_git = _make_executable(tmp_path / "client-bin" / _git_name())
    portable_git = _make_executable(tmp_path / "portable" / _git_name())
    client_git = _make_executable(tmp_path / "client-portable" / _git_name())
    monkeypatch.delenv("GIT_PYTHON_GIT_EXECUTABLE", raising=False)
    with_override = _client(
        str(path_git.parent), project, GIT_PYTHON_GIT_EXECUTABLE=str(client_git)
    )
    without_override = _client(str(path_git.parent), project)

    with using_session_environment(with_override):
        assert session_git_executable(cwd=project) == str(client_git.resolve())
    with using_session_environment(without_override):
        assert session_git_executable(cwd=project) == str(path_git.resolve())
    with using_session_environment(
        _client(str(path_git.parent), project, GIT_PYTHON_GIT_EXECUTABLE="git")
    ):
        assert session_git_executable(cwd=project) is None
    monkeypatch.setenv("GIT_PYTHON_GIT_EXECUTABLE", str(portable_git))
    with using_session_environment(with_override):
        assert session_git_executable(cwd=project) == str(portable_git.resolve())


def test_session_git_is_found_again_once_its_file_is_gone(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    first = _make_executable(tmp_path / "first-bin" / _git_name())
    second = _make_executable(tmp_path / "second-bin" / _git_name())
    path = os.pathsep.join((str(first.parent), str(second.parent)))

    with using_session_environment(_client(path, project)):
        assert session_git_executable(cwd=project) == str(first.resolve())
        first.unlink()
        assert session_git_executable(cwd=project) == str(second.resolve())


def test_ssh_is_the_one_on_the_client_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    ssh_name = "ssh.exe" if is_windows() else "ssh"
    process_ssh = _make_executable(tmp_path / "process-bin" / ssh_name)
    client_ssh = _make_executable(tmp_path / "client-bin" / ssh_name)
    monkeypatch.setenv("PATH", str(process_ssh.parent))

    with using_session_environment(_client(str(client_ssh.parent), project)):
        assert resolve_ssh_executable(cwd=project) == str(client_ssh.resolve())
    with using_session_environment(_client(str(tmp_path / "empty"), project)):
        assert resolve_ssh_executable(cwd=project) is None


def test_a_session_never_takes_the_git_gitpython_imports_with_for_an_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # GitPython's import holds its executable in the process environment for a
    # moment; on a server without git, that is the importing session's.
    project = tmp_path / "project"
    project.mkdir()
    importing_git = _make_executable(tmp_path / "importing-bin" / _git_name())
    client_git = _make_executable(tmp_path / "client-bin" / _git_name())
    monkeypatch.setenv("PATH", "")
    monkeypatch.delitem(sys.modules, "git")

    with platform_module.git_python_import_environment(str(importing_git)):
        assert os.environ["GIT_PYTHON_GIT_EXECUTABLE"] == str(importing_git)
        with using_session_environment(_client(str(client_git.parent), project)):
            assert session_git_executable(cwd=project) == str(client_git.resolve())
        assert configure_git_python_executable(cwd=project) is None
    assert "GIT_PYTHON_GIT_EXECUTABLE" not in os.environ
    # A reader that read the variable during the import, and checks after it.
    monkeypatch.setenv("GIT_PYTHON_GIT_EXECUTABLE", str(importing_git))
    with using_session_environment(_client(str(client_git.parent), project)):
        assert session_git_executable(cwd=project) == str(client_git.resolve())
