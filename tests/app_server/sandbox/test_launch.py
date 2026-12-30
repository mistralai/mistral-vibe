from __future__ import annotations

from pathlib import Path

import pytest

from tests.stubs.fake_platform_sandbox import FakePlatformSandbox
from vibe.app_server.sandbox import (
    FileSystemAccessMode,
    FileSystemSandboxEntry,
    FileSystemSandboxPolicy,
    FileSystemSpecialPath,
    NetworkOff,
    SandboxDenialReason,
    SandboxLaunch,
    SandboxManager,
    SandboxType,
    SandboxUnavailableError,
)


def _launch(tmp_path: Path, project_roots: tuple[Path, ...]) -> SandboxLaunch:
    project = FileSystemSpecialPath.project_roots()
    return SandboxLaunch(
        command=("tool", "--flag"),
        cwd=tmp_path / "src",
        env={"KEEP": "1"},
        filesystem=FileSystemSandboxPolicy.restricted((
            FileSystemSandboxEntry(project, FileSystemAccessMode.WRITE),
        )),
        blocked_patterns=("**/.env",),
        project_roots=project_roots,
        network=NetworkOff(allow_localhost=True),
        hidden_unix_socket_dirs=(tmp_path / "run",),
    )


@pytest.fixture
def launch(tmp_path: Path) -> SandboxLaunch:
    return _launch(tmp_path, (tmp_path, tmp_path / "other"))


def test_manager_hands_the_launch_to_the_backend_unchanged(
    launch: SandboxLaunch,
) -> None:
    platform = FakePlatformSandbox()
    SandboxManager(platform).transform(launch)

    assert platform.launches == [launch]


def test_launch_without_project_roots_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="at least one project root"):
        _launch(tmp_path, ())


@pytest.mark.parametrize(
    ("reason", "message"),
    [("backend missing", "backend missing"), ("", "linux-bwrap is unavailable")],
)
def test_unavailable_backend_refuses_the_manager(
    launch: SandboxLaunch, reason: str, message: str
) -> None:
    platform = FakePlatformSandbox(SandboxType.LINUX_BWRAP, unavailable_reason=reason)
    with pytest.raises(SandboxUnavailableError, match=message):
        SandboxManager(platform)


@pytest.mark.parametrize("backend", list(SandboxType))
@pytest.mark.parametrize(
    ("exit_code", "stderr"),
    [
        (0, "Permission denied"),
        (1, ""),
        (2, "sandbox/config: invalid setting"),
        (127, "command not found"),
        (1, "connection refused"),
        (-9, ""),
        (137, ""),
        (130, ""),
        (-15, ""),
    ],
)
def test_success_and_ordinary_failures_are_not_denials(
    launch: SandboxLaunch, backend: SandboxType, exit_code: int, stderr: str
) -> None:
    request = SandboxManager(FakePlatformSandbox(backend)).transform(launch)
    assert request.likely_denial(exit_code, stderr=stderr) is None


@pytest.mark.parametrize(
    ("stream", "message", "reason"),
    [
        (
            "stderr",
            "cp: Operation not permitted",
            SandboxDenialReason.OPERATION_NOT_PERMITTED,
        ),
        ("stdout", "file: PERMISSION DENIED", SandboxDenialReason.PERMISSION_DENIED),
        ("stderr", "Read-only file system", SandboxDenialReason.READ_ONLY_FILE_SYSTEM),
    ],
)
@pytest.mark.parametrize("backend", list(SandboxType))
def test_failed_command_can_hint_at_a_denial(
    launch: SandboxLaunch,
    backend: SandboxType,
    stream: str,
    message: str,
    reason: SandboxDenialReason,
) -> None:
    request = SandboxManager(FakePlatformSandbox(backend)).transform(launch)
    assert request.likely_denial(1, **{stream: message}) is reason


@pytest.mark.parametrize("exit_code", [-31, 159])
def test_only_linux_treats_sigsys_as_a_denial(
    launch: SandboxLaunch, exit_code: int
) -> None:
    linux = SandboxManager(FakePlatformSandbox(SandboxType.LINUX_BWRAP))
    mac = SandboxManager(FakePlatformSandbox(SandboxType.MACOS_SEATBELT))
    assert (
        linux.transform(launch).likely_denial(exit_code) is SandboxDenialReason.SIGSYS
    )
    assert mac.transform(launch).likely_denial(exit_code) is None
