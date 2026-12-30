"""A session's git work runs the git its client's ``PATH`` finds, never the
one on the ``PATH`` of the (shared) server process.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import git as git_module
import pytest

from vibe.core.config import ProjectContextConfig
from vibe.core.git import repo as repo_module
from vibe.core.git.errors import GitUnavailableError
from vibe.core.system_prompt import ProjectContextProvider
import vibe.utils.platform as platform_module
from vibe.utils.platform import resolve_git_executable
from vibe.utils.session_environment import SessionEnvironment, using_session_environment

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="logging git wrappers are shell scripts"
)


def _logging_git(folder: Path, real_git: str) -> Path:
    """A git that logs its arguments, one call per line, then runs ``real_git``."""
    folder.mkdir(parents=True)
    log = folder / "calls.log"
    wrapper = folder / "git"
    wrapper.write_text(f'#!/bin/sh\necho "$*" >> "{log}"\nexec "{real_git}" "$@"\n')
    wrapper.chmod(0o755)
    return log


def _calls(log: Path) -> list[str]:
    return log.read_text().splitlines() if log.exists() else []


def _run(real_git: str, cwd: Path, *args: str) -> None:
    subprocess.run(
        [real_git, "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def real_git(monkeypatch: pytest.MonkeyPatch) -> str:
    git = resolve_git_executable()
    if git is None:
        pytest.skip("no trusted git on this machine")
    monkeypatch.delenv("GIT_PYTHON_GIT_EXECUTABLE", raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setattr(platform_module, "_pinned_git_executable", None)
    monkeypatch.setattr(platform_module, "_session_gits", {})
    # Whatever the server pins below, restored for the tests after this one.
    monkeypatch.setattr(
        git_module.Git,
        "GIT_PYTHON_GIT_EXECUTABLE",
        git_module.Git.GIT_PYTHON_GIT_EXECUTABLE,
    )
    return git


@pytest.fixture
def repository(tmp_path: Path, real_git: str) -> Path:
    """A project with one commit, cloned from an upstream it can fetch."""
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _run(real_git, upstream, "init", "-q", "-b", "main")
    (upstream / "README").write_text("hello\n")
    _run(real_git, upstream, "add", "README")
    _run(
        real_git,
        upstream,
        "-c",
        "user.name=Vibe",
        "-c",
        "user.email=vibe@example.com",
        "commit",
        "-q",
        "-m",
        "initial commit",
    )
    project = tmp_path / "project"
    _run(real_git, tmp_path, "clone", "-q", str(upstream), str(project))
    return project.resolve()


def test_session_git_work_never_runs_the_process_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, real_git: str, repository: Path
) -> None:
    process_log = _logging_git(tmp_path / "process-bin", real_git)
    client_log = _logging_git(tmp_path / "client-bin", real_git)
    monkeypatch.setenv("PATH", str(process_log.parent))
    # The server pins its own git before it serves, as a shared server does.
    repo_module.import_git_python()
    process_log.unlink(missing_ok=True)
    client = SessionEnvironment.from_client(
        {"PATH": str(client_log.parent), "HOME": str(tmp_path)}, repository
    )

    with using_session_environment(client):
        with repo_module.GitRepo.open(repository) as checkout:
            assert checkout.status().branch == "main"
            checkout.fetch_branch("origin", "main")
            checkout.add_worktree(tmp_path / "worktree", "feature", branch_created=True)
        provider = ProjectContextProvider(
            ProjectContextConfig(), root_path=repository, environment=client
        )
        provider.prefetch_git_status()
        status = provider.get_git_status()

    assert "Current branch: main" in status
    assert _calls(process_log) == []
    commands = "\n".join(_calls(client_log))
    for expected in ("symbolic-ref", "fetch", "worktree add", "checkout", "branch"):
        assert expected in commands


def test_session_without_git_on_its_path_fails_rather_than_run_the_process_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, real_git: str, repository: Path
) -> None:
    process_log = _logging_git(tmp_path / "process-bin", real_git)
    monkeypatch.setenv("PATH", str(process_log.parent))
    repo_module.import_git_python()
    process_log.unlink(missing_ok=True)
    client = SessionEnvironment.from_client(
        {"PATH": str(tmp_path / "empty-bin")}, repository
    )

    with using_session_environment(client):
        with pytest.raises(GitUnavailableError):
            repo_module.GitRepo.open(repository)
        status = ProjectContextProvider(
            ProjectContextConfig(), root_path=repository, environment=client
        ).get_git_status()

    assert "No trusted Git executable" in status
    assert _calls(process_log) == []


def test_the_status_runs_with_the_session_environment_not_the_process_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, real_git: str, repository: Path
) -> None:
    # The status runs on threads that do not carry the session, so the
    # caller hands it the session's environment: its git sees the client's
    # variables, never another terminal's. Two clients in one folder, with one
    # git, never share a status their own variables did not produce.
    folder = tmp_path / "env-bin"
    folder.mkdir()
    log = folder / "env.log"
    wrapper = folder / "git"
    wrapper.write_text(
        f'#!/bin/sh\necho "${{CLIENT_MARK-}}:${{PROCESS_SECRET-}}" >> "{log}"\n'
        f'exec "{real_git}" "$@"\n'
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("PROCESS_SECRET", "terminal-a")
    for mark in ("terminal-b", "terminal-c"):
        client = SessionEnvironment.from_client(
            {"PATH": str(folder), "CLIENT_MARK": mark}, repository
        )
        provider = ProjectContextProvider(
            ProjectContextConfig(), root_path=repository, environment=client
        )
        provider.prefetch_git_status()
        assert "Current branch: main" in provider.get_git_status()

    assert set(_calls(log)) == {"terminal-b:", "terminal-c:"}


def test_git_python_commands_run_with_the_session_environment_not_the_process_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, real_git: str, repository: Path
) -> None:
    # GitPython starts every command from os.environ: on a shared server, the
    # first terminal's. Plain commands, fetch and worktrees must see the
    # client's agent socket instead, and still run in the C locale GitPython
    # parses. (A variable only the process holds still reaches git: GitPython
    # can add to os.environ, not drop from it; the server's launch allow-list
    # is what keeps such variables out.)
    folder = tmp_path / "env-bin"
    folder.mkdir()
    log = folder / "env.log"
    wrapper = folder / "git"
    wrapper.write_text(
        f'#!/bin/sh\necho "${{SSH_AUTH_SOCK-}}|${{LC_ALL-}}|$*"'
        f' >> "{log}"\nexec "{real_git}" "$@"\n'
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", str(folder))
    monkeypatch.setenv("SSH_AUTH_SOCK", "/terminal-a/agent.sock")
    repo_module.import_git_python()
    log.unlink(missing_ok=True)
    client = SessionEnvironment.from_client(
        {
            "PATH": str(folder),
            "HOME": str(tmp_path),
            "SSH_AUTH_SOCK": "/client/agent.sock",
            "LC_ALL": "fr_FR.UTF-8",
        },
        repository,
    )

    with using_session_environment(client):
        with repo_module.GitRepo.open(repository) as checkout:
            checkout.run("rev-parse", "HEAD")
            checkout.fetch_branch("origin", "main")
            checkout.add_worktree(tmp_path / "worktree", "feature", branch_created=True)

    calls = _calls(log)
    commands = "\n".join(calls)
    for expected in ("rev-parse HEAD", "fetch", "worktree add"):
        assert expected in commands
    assert all(call.startswith("/client/agent.sock|") for call in calls), calls
    assert any(call.startswith("/client/agent.sock|C|-c ") for call in calls), calls


def test_two_sessions_in_one_folder_each_get_the_status_from_their_own_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, real_git: str, repository: Path
) -> None:
    # The status is cached by folder and git: the second session's git runs
    # its own status rather than reuse the first one's.
    monkeypatch.setenv("PATH", "")
    logs = {
        name: _logging_git(tmp_path / f"{name}-bin", real_git)
        for name in ("first", "second")
    }

    for log in logs.values():
        client = SessionEnvironment.from_client({"PATH": str(log.parent)}, repository)
        with using_session_environment(client):
            status = ProjectContextProvider(
                ProjectContextConfig(), root_path=repository, environment=client
            ).get_git_status()
        assert "Current branch: main" in status

    for log in logs.values():
        assert any("branch --show-current" in call for call in _calls(log))
