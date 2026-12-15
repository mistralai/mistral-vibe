"""A sandboxed session reads its workspace context through its adapter.

The adapter runs every command in a real subprocess and reads files from disk,
so a sandboxed session and a host session over the same directory must see the
same git metadata and AGENTS.md docs.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
import os
from pathlib import Path, PureWindowsPath
import shlex
import sys
from typing import cast

import pytest

pytest.importorskip("mistralai_vibe_local_harness.vibe")

from mistralai.vibe.harness._project_instructions import LookupRequest, lookup_command

from mistralai_vibe_local_harness.vibe import (
    SandboxCommandTimeoutError,
    SandboxExecResult,
    SandboxUnavailableError,
)
from tests.stubs.local_sandbox import (
    ROOT_DOC,
    SUB_DOC,
    RecordingSandbox,
    build_trusted_project,
)
from vibe.app_server import _sandbox_workspace
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess
from vibe.app_server._sandbox_workspace import (
    find_sandbox_subdirectory_agents_md,
    sandbox_git_status,
)
from vibe.app_server._unified_harness_backend_adapter import UnifiedSessionSettings
from vibe.app_server.protocol import SessionOptions
from vibe.core.config import ProjectContextConfig
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.trusted_folders import trusted_folders_manager
from vibe.utils.agents_md import AgentsMdLookupError

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the sandbox runs POSIX command lines"
)


@pytest.fixture()
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return build_trusted_project(tmp_path / "project", monkeypatch)


@pytest.mark.asyncio
async def test_a_sandboxed_session_reads_the_same_workspace_context_through_its_adapter(
    project: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A trusted host session and a sandboxed session over the same
    repository, the sandboxed one configured to offer background processes.
    *Do*: Derive both sessions' Core and Runtime configuration.
    *Assert*: The system instructions match, the sandboxed one came through the
    adapter, its background processes run in the sandbox, and no host
    environment travels to its commands.
    """
    # Prepare
    sandbox = RecordingSandbox(project)
    host_process = HarnessProcess(
        HarnessFilesManager(sources=("user", "project")), services=process_services
    )
    monkeypatch.setenv("VIBE_ENABLE_BACKGROUND_PROCESSES", "true")
    sandbox_process = HarnessProcess(sandbox=sandbox, services=process_services)

    # Do
    host = (
        await host_process.build_unified_session_context(
            SessionOptions(cwd=str(project), trust_workspace=True)
        )
    ).derive(UnifiedSessionSettings())
    sandboxed_context = await sandbox_process.build_unified_session_context(
        SessionOptions()
    )
    sandboxed = sandboxed_context.derive(UnifiedSessionSettings())

    # Assert
    instructions = sandboxed.core_config.system_instructions
    assert instructions == host.core_config.system_instructions
    assert ROOT_DOC in instructions
    assert "Add the notes" in instructions
    assert "main" in instructions
    assert str(project / "AGENTS.md") in sandbox.reads
    assert any(
        shlex.split(command)[:4]
        == ["git", "-c", "core.fsmonitor=", "--no-optional-locks"]
        for command in sandbox.commands
    )
    assert sandboxed.adapter_config.sandbox is sandbox
    assert sandboxed.adapter_config.workspace.cwd == project
    assert sandboxed.adapter_config.process_authority == "sandbox"
    assert sandboxed.adapter_config.env == {}
    assert host.adapter_config.env
    tools = sandboxed.core_config.settings.tools
    assert tools.background_processes.mode == "enabled"
    assert sandboxed_context.config_orchestrator.config.enable_background_processes
    assert host.core_config.settings.tools.background_processes.mode == "enabled"
    assert tools.command_environment.mode == "unix"
    await host_process.close()
    await sandbox_process.close()


@pytest.mark.asyncio
async def test_a_sandboxed_session_in_a_subdirectory_reads_docs_up_to_its_workspace(
    project: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A host session started in a subdirectory of a trusted repository,
    and a sandboxed one started in the same subdirectory of its workspace.
    *Do*: Derive both sessions' system instructions.
    *Assert*: They match, and both hold the subdirectory's AGENTS.md and the one
    above it at the repository root, read through the adapter.
    """
    # Prepare
    monkeypatch.setattr(trusted_folders_manager, "find_trust_root", lambda _: project)
    sandbox = RecordingSandbox(project)
    host_process = HarnessProcess(
        HarnessFilesManager(sources=("user", "project")), services=process_services
    )
    sandbox_process = HarnessProcess(sandbox=sandbox, services=process_services)
    subdirectory = str(project / "sub")

    # Do
    host = (
        await host_process.build_unified_session_context(
            SessionOptions(cwd=subdirectory, trust_workspace=True)
        )
    ).derive(UnifiedSessionSettings())
    sandboxed = (
        await sandbox_process.build_unified_session_context(
            SessionOptions(cwd=subdirectory)
        )
    ).derive(UnifiedSessionSettings())

    # Assert
    instructions = sandboxed.core_config.system_instructions
    assert instructions == host.core_config.system_instructions
    assert ROOT_DOC in instructions
    assert SUB_DOC in instructions
    assert str(project / "AGENTS.md") in sandbox.reads
    await host_process.close()
    await sandbox_process.close()


@pytest.mark.asyncio
async def test_a_sandboxed_session_without_git_says_so_like_the_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A sandbox workspace that is not a git repository.
    *Do*: Derive the session's system instructions.
    *Assert*: The project context reports no repository instead of failing.
    """
    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    process = HarnessProcess(
        sandbox=RecordingSandbox(tmp_path), services=process_services
    )

    # Do
    derived = (await process.build_unified_session_context(SessionOptions())).derive(
        UnifiedSessionSettings()
    )

    # Assert
    assert "Not a git repository or git not available" in (
        derived.core_config.system_instructions
    )
    await process.close()


class _TimedSandbox(RecordingSandbox):
    """A Recording Sandbox that also records each command's time limit."""

    def __init__(self, workspace: Path) -> None:
        super().__init__(workspace)
        self.timeouts: list[float | None] = []

    async def execute(
        self, command: str, cwd: str, timeout: float | None
    ) -> SandboxExecResult:
        self.timeouts.append(timeout)
        return await super().execute(command, cwd, timeout)


@pytest.mark.asyncio
async def test_a_sandboxed_session_reads_git_metadata_in_one_round_trip(
    project: Path,
) -> None:
    """*Prepare*: A sandbox over a repository, and the default 2s git timeout.
    *Do*: Read the git metadata section through the sandbox.
    *Assert*: It names the branch, and took one sandbox call, with a time
    limit longer than the 2s meant for git on the host.
    """
    # Prepare
    sandbox = _TimedSandbox(project)
    config = ProjectContextConfig()

    # Do
    section = await sandbox_git_status(sandbox, config, cwd=project)

    # Assert
    assert "Current branch: main" in section
    assert len(sandbox.commands) == 1
    assert sandbox.timeouts == [10.0]


class _AnsweringSandbox(RecordingSandbox):
    """A Recording Sandbox whose commands all get ``answer``, or raise it."""

    def __init__(self, workspace: Path, answer: SandboxExecResult | Exception) -> None:
        super().__init__(workspace)
        self.answer = answer

    async def execute(
        self, command: str, cwd: str, timeout: float | None
    ) -> SandboxExecResult:
        self.commands.append(command)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.mark.parametrize(
    ("answer", "error", "message"),
    [
        (
            ConnectionError("sandbox is gone"),
            SandboxUnavailableError,
            "Sandbox failed to look up AGENTS.md below {project}: sandbox is gone",
        ),
        (
            ConnectionError(),
            SandboxUnavailableError,
            "Sandbox failed to look up AGENTS.md below {project}: ConnectionError",
        ),
        (
            SandboxCommandTimeoutError("stopped", timeout=12.5),
            TimeoutError,
            "The AGENTS.md lookup below {project} did not end within 12.5s",
        ),
        (
            SandboxCommandTimeoutError("stopped"),
            TimeoutError,
            "The AGENTS.md lookup below {project} did not end within 30s",
        ),
        (
            SandboxExecResult(
                exit_code=3, stdout=";", stderr="cannot enter the root folder\n"
            ),
            AgentsMdLookupError,
            "The AGENTS.md lookup below {project} exited with 3: cannot enter the "
            "root folder",
        ),
        (
            SandboxExecResult(
                exit_code=4, stdout=";", stderr="the lookup needs base64 and head\n"
            ),
            AgentsMdLookupError,
            "The AGENTS.md lookup below {project} exited with 4: the lookup needs "
            "base64 and head",
        ),
        (
            SandboxExecResult(exit_code=-1, stdout="", stderr=" \n"),
            AgentsMdLookupError,
            "The AGENTS.md lookup below {project} exited with -1",
        ),
        (
            SandboxExecResult(exit_code=0, stdout="sh: 1: syntax error", stderr=""),
            AgentsMdLookupError,
            "The AGENTS.md lookup below {project} printed what it could not read: "
            "the lookup's output ends before its last record, after 19 characters",
        ),
        (
            SandboxExecResult(exit_code=0, stdout=";= 1;", stderr=""),
            AgentsMdLookupError,
            "The AGENTS.md lookup below {project} printed what it could not read: "
            "the lookup's last record does not count its 0 records",
        ),
    ],
    ids=[
        "sandbox-gone",
        "sandbox-gone-saying-nothing",
        "timed-out-at-the-sandboxs-limit",
        "timed-out",
        "root-not-entered",
        "no-base64",
        "exited-saying-nothing",
        "not-a-lookup",
        "records-missing",
    ],
)
@pytest.mark.asyncio
async def test_a_failed_lookup_leaves_its_directories_unchecked(
    project: Path,
    answer: SandboxExecResult | Exception,
    error: type[Exception],
    message: str,
) -> None:
    """*Prepare*: A sandbox that fails the AGENTS.md lookup, stops it at its
    own time limit or at the lookup's 30s, or whose lookup exits with an error
    or prints what is not a whole lookup's output; and a directory already
    checked.
    *Do*: Look up the docs of a file two directories below the root.
    *Assert*: The failure propagates, saying what failed, in one command, and
    only the directory checked before is still checked: the next read looks
    again.
    """
    # Prepare
    sandbox = _AnsweringSandbox(project, answer)
    checked = {project / "other"}

    # Do
    with pytest.raises(error) as raised:
        await find_sandbox_subdirectory_agents_md(
            sandbox, project / "pkg" / "mod" / "a.py", [project], checked=checked
        )

    # Assert
    assert str(raised.value) == message.format(project=project)
    assert len(sandbox.commands) == 1
    assert checked == {project / "other"}


class _HangingSandbox(RecordingSandbox):
    """A Recording Sandbox whose commands never end."""

    def __init__(self, workspace: Path) -> None:
        super().__init__(workspace)
        self.started = asyncio.Event()

    async def execute(
        self, command: str, cwd: str, timeout: float | None
    ) -> SandboxExecResult:
        self.commands.append(command)
        self.started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


@pytest.mark.asyncio
async def test_a_cancelled_lookup_leaves_its_directories_unchecked(
    project: Path,
) -> None:
    """*Prepare*: A sandbox whose AGENTS.md lookup never ends.
    *Do*: Look up the docs of a file below the root, and cancel the lookup
    while the command runs.
    *Assert*: The directories it marked as checked are unchecked again.
    """
    # Prepare
    sandbox = _HangingSandbox(project)
    checked: set[Path] = set()
    lookup = asyncio.create_task(
        find_sandbox_subdirectory_agents_md(
            sandbox, project / "pkg" / "a.py", [project], checked=checked
        )
    )
    await sandbox.started.wait()
    marked = set(checked)

    # Do
    lookup.cancel()
    with pytest.raises(asyncio.CancelledError):
        await lookup

    # Assert
    assert marked == {project / "pkg"}
    assert checked == set()


@pytest.mark.asyncio
async def test_a_lookup_is_given_posix_paths_whatever_the_hosts_are(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A sandbox below whose root an AGENTS.md sits two directories
    down, and a host whose paths are Windows paths, written with backslashes.
    *Do*: Look up the docs of a file beside it.
    *Assert*: The lookup is given the root and the directories with forward
    slashes, and finds the doc.
    """
    # Prepare
    (project / "pkg" / "mod").mkdir(parents=True)
    (project / "pkg" / "mod" / "AGENTS.md").write_text("# Module", encoding="utf-8")
    requests: list[tuple[str, list[str]]] = []

    def recording(
        root: str, folders: Sequence[str], names: Sequence[str], budget: int
    ) -> LookupRequest:
        requests.append((root, list(folders)))
        return lookup_command(root, folders, names, budget)

    monkeypatch.setattr(_sandbox_workspace, "lookup_command", recording)
    monkeypatch.setattr(
        _sandbox_workspace,
        "sandbox_path",
        lambda path, cwd=None: PureWindowsPath(os.fspath(path)),
    )
    windows_project = PureWindowsPath(project)

    # Do
    docs = await find_sandbox_subdirectory_agents_md(
        RecordingSandbox(project),
        cast(Path, windows_project / "pkg" / "mod" / "a.py"),
        [cast(Path, windows_project)],
    )

    # Assert
    assert str(windows_project).startswith("\\")
    assert requests == [
        (str(project), [str(project / "pkg"), str(project / "pkg" / "mod")])
    ]
    assert [(doc.directory, doc.text) for doc in docs] == [
        (windows_project / "pkg" / "mod", "# Module")
    ]


@pytest.mark.asyncio
async def test_a_lookup_looks_in_the_32_directories_nearest_the_file(
    project: Path,
) -> None:
    """*Prepare*: 40 nested directories below the root, an AGENTS.md in the
    outermost and in the innermost.
    *Do*: Look up the docs of a file in the innermost.
    *Assert*: Only the innermost doc comes back: the lookup looked in the 32
    directories nearest the file, which it marked as checked.
    """
    # Prepare
    directories = [project / "d"]
    for _ in range(39):
        directories.append(directories[-1] / "d")
    directories[-1].mkdir(parents=True)
    (directories[0] / "AGENTS.md").write_text("# Outermost", encoding="utf-8")
    (directories[-1] / "AGENTS.md").write_text("# Innermost", encoding="utf-8")
    checked: set[Path] = set()

    # Do
    docs = await find_sandbox_subdirectory_agents_md(
        RecordingSandbox(project), directories[-1] / "a.py", [project], checked=checked
    )

    # Assert
    assert [(doc.directory, doc.text) for doc in docs] == [
        (directories[-1], "# Innermost")
    ]
    assert checked == set(directories[8:])


@pytest.mark.asyncio
async def test_a_lookup_does_not_need_the_workspace_to_exist(tmp_path: Path) -> None:
    """*Prepare*: A sandbox whose workspace is gone, and a second open root
    with an AGENTS.md below it.
    *Do*: Look up the docs of a file beside that AGENTS.md.
    *Assert*: The doc is found: the lookup does not run in the workspace.
    """
    # Prepare
    workspace = tmp_path / "workspace"
    other = tmp_path / "other"
    (other / "pkg").mkdir(parents=True)
    (other / "pkg" / "AGENTS.md").write_text("# Package", encoding="utf-8")

    # Do
    docs = await find_sandbox_subdirectory_agents_md(
        RecordingSandbox(workspace), other / "pkg" / "a.py", [workspace, other]
    )

    # Assert
    assert not workspace.exists()
    assert [(doc.directory, doc.text) for doc in docs] == [(other / "pkg", "# Package")]
