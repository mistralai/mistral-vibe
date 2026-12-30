"""Who may read the processes' loopback registry: only the user, since a
token there is all that keeps another local user out of the 127.0.0.1 port it
guards. The Windows paths run on every OS with fakes; the DACL Windows
reports is checked in ``test_shared_pipe_windows.py``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
import contextlib
import json
import os
from pathlib import Path
import stat
import sys
from typing import IO, Any

import pytest
import pytest_asyncio

from vibe.app_server import _turns_in_flight_peers
from vibe.app_server._left_turns_claim import take_lock
from vibe.app_server._run_dir import RUN_DIR_MODE, RunDirRejected
from vibe.app_server._turns_in_flight_peers import (
    REGISTRATION_MODE,
    ProcessUnreachable,
    TurnsInFlightPeers,
    _register,
    _unregister,
    prepare_registry_dir,
    write_registration,
)
from vibe.app_server._win_security import owner_only_file_sddl
from vibe.app_server.protocol import TurnsInFlightReadResponse

_USER = "S-1-5-21-1-2-3-1001"
_OWNER = ("cli", "org", "ws", "alice")
_PLANTED_PID = 999

posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX modes and owners"
)


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


@contextlib.contextmanager
def _umask(mask: int) -> Iterator[None]:
    previous = os.umask(mask)
    try:
        yield
    finally:
        os.umask(previous)


@posix_only
def test_a_registration_and_its_directory_are_the_users_only(tmp_path: Path) -> None:
    registry = tmp_path / "app-servers"

    with _umask(0):
        lock = _register(registry, "server", 1, "token", 42)
    try:
        assert _mode(registry) == RUN_DIR_MODE
        assert _mode(registry / "server.json") == REGISTRATION_MODE
    finally:
        _unregister(registry, "server", lock)


@posix_only
def test_the_token_is_never_in_a_file_others_may_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = tmp_path / "app-servers"
    replace = os.replace
    renamed: list[tuple[int, bytes]] = []

    def watched(source: str | os.PathLike[str], target: str | os.PathLike[str]) -> None:
        renamed.append((_mode(Path(source)), Path(source).read_bytes()))
        replace(source, target)

    monkeypatch.setattr(os, "replace", watched)
    with _umask(0):
        lock = _register(registry, "server", 1, "secret-token", 42)
    _unregister(registry, "server", lock)

    [(mode, content)] = renamed
    assert b"secret-token" in content
    assert mode == REGISTRATION_MODE


@posix_only
def test_a_registry_others_may_enter_is_made_the_users_only(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # What a build before this one left: a plain mkdir under a 022 umask.
    registry = tmp_path / "app-servers"
    registry.mkdir()
    registry.chmod(0o755)

    lock = _register(registry, "server", 1, "token", 42)
    _unregister(registry, "server", lock)

    assert _mode(registry) == RUN_DIR_MODE
    assert "owner-only: its mode was 755" in caplog.text


@posix_only
def test_a_registry_others_may_write_in_is_refused_and_left_as_it_is(
    tmp_path: Path,
) -> None:
    # What they put there stays once the mode is narrowed.
    registry = tmp_path / "app-servers"
    registry.mkdir()
    registry.chmod(0o777)

    with pytest.raises(
        RunDirRejected,
        match=r"others may have written in it\. Remove it; Vibe makes a new one",
    ):
        _register(registry, "server", 1, "token", 42)

    assert _mode(registry) == 0o777
    assert list(registry.iterdir()) == []


@posix_only
def test_a_registry_that_is_a_link_is_refused(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    registry = tmp_path / "app-servers"
    registry.symlink_to(elsewhere, target_is_directory=True)

    with pytest.raises(RunDirRejected, match="is a symbolic link"):
        _register(registry, "server", 1, "token", 42)

    assert list(elsewhere.iterdir()) == []


@posix_only
def test_a_registry_that_is_not_a_directory_is_refused(tmp_path: Path) -> None:
    registry = tmp_path / "app-servers"
    registry.write_bytes(b"")

    with pytest.raises(RunDirRejected, match="is not a directory"):
        prepare_registry_dir(registry)


@posix_only
def test_a_registry_of_another_user_is_refused_and_left_as_it_is(
    tmp_path: Path,
) -> None:
    registry = tmp_path / "app-servers"
    registry.mkdir()
    registry.chmod(0o755)

    with pytest.raises(RunDirRejected, match="belongs to uid"):
        prepare_registry_dir(registry, euid=os.geteuid() + 1)

    assert _mode(registry) == 0o755


class _Planted:
    """A registration someone else put in the registry: its lock held, its
    port one that counts who connects.
    """

    def __init__(self, directory: Path, server: asyncio.Server) -> None:
        self.directory = directory
        self.server = server
        self.connections = 0
        self.lock: IO[bytes] | None = None


@pytest_asyncio.fixture
async def planted(tmp_path: Path) -> AsyncIterator[_Planted]:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    found: list[_Planted] = []

    async def count(_r: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        found[0].connections += 1
        writer.close()

    server = await asyncio.start_server(count, "127.0.0.1", 0)
    found.append(_Planted(elsewhere, server))
    port: int = server.sockets[0].getsockname()[1]
    found[0].lock = take_lock(elsewhere / "planted.lock")
    (elsewhere / "planted.json").write_text(
        json.dumps({"process_id": _PLANTED_PID, "port": port, "token": "t"})
    )
    (elsewhere / "planted.states").write_bytes(b"")
    try:
        yield found[0]
    finally:
        assert found[0].lock is not None
        found[0].lock.close()
        server.close()
        await server.wait_closed()


async def _never(*_: object) -> Any:
    raise AssertionError("never asked")


async def _ask_everything(peers: TurnsInFlightPeers) -> None:
    """Every way this process asks its peers."""
    assert await peers.read(_OWNER, True) == ([], [])
    assert await peers.interrupt(_OWNER, True) == ([], [])
    assert await peers.read_pending_callbacks(_OWNER, True) == ([], [])
    peers.tell_states_changed(_OWNER, "session")
    with pytest.raises(ProcessUnreachable):
        await peers.answer_held(_PLANTED_PID, "session", "session/read", {})
    await asyncio.sleep(0.1)


@posix_only
@pytest.mark.asyncio
async def test_a_process_whose_registry_is_refused_neither_listens_nor_asks(
    tmp_path: Path, planted: _Planted, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = tmp_path / "app-servers"
    registry.symlink_to(planted.directory, target_is_directory=True)
    listeners: list[asyncio.Server] = []
    start_server = asyncio.start_server

    async def recorded(*args: Any, **kwargs: Any) -> asyncio.Server:
        server = await start_server(*args, **kwargs)
        listeners.append(server)
        return server

    monkeypatch.setattr(_turns_in_flight_peers.asyncio, "start_server", recorded)
    peers = TurnsInFlightPeers(_never, registry)
    try:
        with pytest.raises(RunDirRejected):
            await peers.start()
        monkeypatch.undo()
        [listener] = listeners
        assert not listener.is_serving()

        await _ask_everything(peers)
    finally:
        await peers.close()

    assert planted.connections == 0
    assert sorted(path.name for path in planted.directory.iterdir()) == [
        "planted.json",
        "planted.lock",
        "planted.states",
    ]


@posix_only
@pytest.mark.asyncio
async def test_a_process_that_never_registered_asks_no_peer_of_a_refused_registry(
    tmp_path: Path, planted: _Planted, caplog: pytest.LogCaptureFixture
) -> None:
    registry = tmp_path / "app-servers"
    registry.symlink_to(planted.directory, target_is_directory=True)
    peers = TurnsInFlightPeers(_never, registry)

    await _ask_everything(peers)
    await peers.close()

    assert planted.connections == 0
    assert "Asks no other app-server process" in caplog.text
    assert "Remove it; Vibe makes a new one when it restarts" in caplog.text


@posix_only
@pytest.mark.asyncio
async def test_a_reader_makes_a_registry_others_may_enter_owner_only_and_asks_it(
    tmp_path: Path,
) -> None:
    registry = tmp_path / "app-servers"
    registry.mkdir()
    registry.chmod(0o755)

    async def listed(*_: object) -> TurnsInFlightReadResponse:
        return TurnsInFlightReadResponse(status="listed")

    holder = TurnsInFlightPeers(listed, registry, process_id=222)
    await holder.start()
    registry.chmod(0o755)
    reader = TurnsInFlightPeers(_never, registry, process_id=111)
    try:
        answers, unanswered = await reader.read(_OWNER, True)
    finally:
        await holder.close()
        await reader.close()

    assert [answer.status for answer in answers] == ["listed"]
    assert unanswered == []
    assert _mode(registry) == RUN_DIR_MODE


def test_on_windows_the_registry_directory_is_left_to_each_file(tmp_path: Path) -> None:
    registry = tmp_path / "app-servers"

    prepare_registry_dir(registry, windows=True)

    assert not registry.exists()


class _PrivateCreator:
    """``CreateFileW`` with an owner-only DACL, as Windows answers it."""

    def __init__(self, error: OSError | None = None) -> None:
        self.created: list[Path] = []
        self.error = error

    def __call__(self, path: Path) -> None:
        if self.error is not None:
            raise self.error
        with path.open("xb"):
            pass
        self.created.append(path)


def test_on_windows_a_registration_holds_the_token_only_once_owner_only(
    tmp_path: Path,
) -> None:
    create = _PrivateCreator()
    target = tmp_path / "server.json"

    write_registration(target, b'{"token": "t"}', windows=True, create_private=create)

    [temp] = create.created
    assert temp.parent == tmp_path
    assert not temp.exists()
    assert json.loads(target.read_bytes()) == {"token": "t"}


def test_on_windows_a_registration_replaces_the_previous_one_whole(
    tmp_path: Path,
) -> None:
    target = tmp_path / "server.json"
    target.write_bytes(b"old")

    write_registration(target, b"new", windows=True, create_private=_PrivateCreator())

    assert target.read_bytes() == b"new"
    assert [path.name for path in tmp_path.iterdir()] == ["server.json"]


def test_on_windows_no_token_is_written_when_the_file_cannot_be_made_owner_only(
    tmp_path: Path,
) -> None:
    target = tmp_path / "server.json"
    create = _PrivateCreator(PermissionError("denied"))

    with pytest.raises(PermissionError):
        write_registration(target, b"token", windows=True, create_private=create)

    assert list(tmp_path.iterdir()) == []


def test_on_windows_a_registration_that_fails_midway_leaves_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "server.json"

    def refuse(*_: object) -> None:
        raise PermissionError("in use")

    monkeypatch.setattr(os, "replace", refuse)
    with pytest.raises(PermissionError):
        write_registration(
            target, b"token", windows=True, create_private=_PrivateCreator()
        )

    assert list(tmp_path.iterdir()) == []


def test_the_registration_dacl_lets_in_the_user_and_system_only() -> None:
    assert owner_only_file_sddl(_USER) == f"O:{_USER}D:P(A;;FA;;;{_USER})(A;;FA;;;SY)"
