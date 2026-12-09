"""The shared app server's access checks as on Windows, with made-up answers
from the OS: they run on every OS. ``test_shared_pipe_windows`` runs them
against real processes.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
import contextlib
from pathlib import Path

import pytest

from vibe.app_server import _shared_access
from vibe.app_server._peer_process import ConnectedPeer, FileId
from vibe.app_server._shared_access import AccessChecks, SharedPeerChecks
from vibe.app_server._shared_hello import HelloIntent, HelloPeer, NotAllowedReason

_SERVER = 100
_CLIENT = 300
_CLI = FileId(device=1, inode=2)


_JOB = 0x1F4


@pytest.fixture
def checks() -> AccessChecks:
    return AccessChecks(server_pid=_SERVER, cli=_CLI, windows=True, job=_JOB)


@pytest.mark.parametrize(
    ("in_job", "refused"),
    [(False, None), (True, "started_by_a_session"), (None, "started_by_a_session")],
)
def test_a_windows_peer_passes_check_2_only_outside_the_servers_job(
    checks: AccessChecks,
    monkeypatch: pytest.MonkeyPatch,
    in_job: bool | None,
    refused: NotAllowedReason | None,
) -> None:
    asked: list[tuple[int, int]] = []

    def windows_in_job(pid: int, job: int) -> bool | None:
        asked.append((pid, job))
        return in_job

    monkeypatch.setattr(_shared_access, "windows_in_job", windows_in_job)
    # Windows has no POSIX session, nor cgroup; and its parent chain is not
    # read.
    monkeypatch.setattr(_shared_access, "session_id", _never)
    monkeypatch.setattr(_shared_access, "cgroup", _never)
    monkeypatch.setattr(_shared_access, "is_descendant", _never)

    assert checks.before_hello(_CLIENT) == refused
    assert asked == [(_CLIENT, _JOB)]


def test_a_windows_server_without_a_job_of_its_own_refuses_every_peer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_shared_access, "windows_in_job", _never)
    checks = AccessChecks(server_pid=_SERVER, cli=_CLI, windows=True)

    assert checks.before_hello(_CLIENT) == "started_by_a_session"


def test_this_servers_checks_take_the_job_it_joined(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_shared_access, "this_builds_cli", lambda: None)

    checks = AccessChecks.for_this_server(
        build="1.0.0", test_cli=None, cgroup=None, job=_JOB
    )

    assert checks.job == _JOB


def _never(*_args: object) -> None:
    raise AssertionError("not read on Windows")


@pytest.mark.parametrize(
    ("file", "intent", "refused"),
    [
        (_CLI, "connect", None),
        (FileId(device=1, inode=3), "connect", "not_vibe_cli"),
        (None, "connect", "not_vibe_cli"),
    ],
)
def test_a_windows_connect_takes_this_builds_cli_by_file_id(
    checks: AccessChecks,
    monkeypatch: pytest.MonkeyPatch,
    file: FileId | None,
    intent: HelloIntent,
    refused: NotAllowedReason | None,
) -> None:
    monkeypatch.setattr(_shared_access, "executable_id", lambda _pid: file)

    assert checks.for_intent(_CLIENT, intent) == refused


@pytest.mark.parametrize(
    ("image", "refused"),
    [
        (Path("C:/Users/me/.vibe/bin/vibe-rs.exe"), None),
        (Path("C:/Users/me/.vibe/bin/VIBE-RS.EXE"), None),
        (Path("C:/Windows/System32/cmd.exe"), "not_vibe_cli"),
        (None, "not_vibe_cli"),
    ],
)
def test_windows_status_takes_a_cli_named_in_any_case(
    checks: AccessChecks,
    monkeypatch: pytest.MonkeyPatch,
    image: Path | None,
    refused: NotAllowedReason | None,
) -> None:
    # Another build's CLI.
    monkeypatch.setattr(
        _shared_access, "executable_id", lambda _pid: FileId(device=1, inode=9)
    )
    monkeypatch.setattr(_shared_access, "executable", lambda _pid: image)

    assert checks.for_intent(_CLIENT, "status") == refused
    assert checks.for_intent(_CLIENT, "stop") == refused


class _Checks:
    def before_hello(self, pid: int) -> NotAllowedReason | None:
        return None if pid == _CLIENT else "started_by_a_session"

    def for_intent(self, pid: int, intent: HelloIntent) -> NotAllowedReason | None:
        return None


def _pipe_peer(peer: ConnectedPeer | None) -> HelloPeer:
    @contextlib.contextmanager
    def connected() -> Iterator[ConnectedPeer | None]:
        yield peer

    return HelloPeer(_CLIENT, None, connected=connected)


@pytest.mark.asyncio
async def test_a_pipe_peer_is_checked_through_the_process_the_server_holds() -> None:
    checks = SharedPeerChecks(_Checks())  # pyright: ignore[reportArgumentType]

    running = _pipe_peer(ConnectedPeer(_CLIENT, lambda: True))
    assert await checks.before_hello(running) is None
    assert await checks.for_intent(running, "connect") is None


@pytest.mark.asyncio
async def test_a_pipe_peer_that_exited_or_cannot_be_held_is_refused() -> None:
    checks = SharedPeerChecks(_Checks())  # pyright: ignore[reportArgumentType]

    exits = _pipe_peer(ConnectedPeer(_CLIENT, lambda: False))
    assert await checks.before_hello(exits) == "started_by_a_session"
    assert await checks.for_intent(exits, "connect") == "not_vibe_cli"
    gone = _pipe_peer(None)
    assert await checks.before_hello(gone) == "started_by_a_session"
    unknown = HelloPeer(_CLIENT, None)
    assert await asyncio.wait_for(checks.for_intent(unknown, "status"), 5) == (
        "not_vibe_cli"
    )
