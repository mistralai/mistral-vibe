"""What the OS says about a peer process: real processes and connections for
the process that connected, the parent chain and the executable, a made-up
``/proc`` and cgroup file system for cgroups.
"""

from __future__ import annotations

from collections.abc import Iterator
import errno
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
from typing import cast

import pytest

from tests.app_server._programs import copy_of_sleep
from vibe.app_server import _peer_process
from vibe.app_server._peer_process import (
    FileId,
    ProcessHandles,
    cgroup,
    connected_peer,
    executable,
    executable_id,
    held_process_peer,
    in_cgroup,
    is_descendant,
    move_to_own_cgroup,
    parent_pid,
)
from vibe.app_server._process._posix_exit_descriptor import open_posix_exit_descriptor

_posix_only = pytest.mark.skipif(
    sys.platform not in {"darwin", "linux"}, reason="macOS and Linux reads"
)


@pytest.fixture
def sleeper() -> Iterator[subprocess.Popen[bytes]]:
    """A child of this process that waits, stopped by its pid."""
    process = subprocess.Popen(["/bin/sleep", "60"])
    try:
        yield process
    finally:
        process.kill()
        process.wait()


@_posix_only
@pytest.mark.usefixtures("host_platform")
def test_the_parent_chain_is_read(sleeper: subprocess.Popen[bytes]) -> None:
    assert parent_pid(sleeper.pid) == os.getpid()
    assert parent_pid(os.getpid()) == os.getppid()
    assert is_descendant(sleeper.pid, os.getpid()) is True
    assert is_descendant(os.getpid(), os.getpid()) is True
    assert is_descendant(os.getpid(), sleeper.pid) is False


@_posix_only
@pytest.mark.usefixtures("host_platform")
def test_a_process_that_is_gone_is_unknown() -> None:
    gone = subprocess.Popen(["/bin/sleep", "0"])
    gone.wait()

    assert parent_pid(gone.pid) is None
    assert executable(gone.pid) is None
    assert is_descendant(gone.pid, os.getpid()) is None


@_posix_only
@pytest.mark.usefixtures("host_platform")
def test_the_executable_is_the_file_the_process_runs(tmp_path: Path) -> None:
    # A copy under another name and path: the file, not the name, counts.
    binary = copy_of_sleep(tmp_path / "vibe-rs")
    process = subprocess.Popen([str(binary), "60"])
    try:
        assert executable(process.pid) == binary.resolve()
        assert executable_id(process.pid) == FileId.of(binary)
        assert executable_id(process.pid) != FileId.of("/bin/sleep")
    finally:
        process.kill()
        process.wait()


def test_a_chain_that_loops_or_breaks_is_unknown() -> None:
    loop = {10: 11, 11: 10}
    broken = {10: 11}

    assert is_descendant(10, 99, parent=loop.get) is None
    assert is_descendant(10, 99, parent=broken.get) is None
    assert is_descendant(10, 11, parent=broken.get) is True
    assert is_descendant(10, 99, parent={10: 1}.get) is False


def test_a_cgroup_is_read_from_the_unified_line(tmp_path: Path) -> None:
    (tmp_path / "42").mkdir()
    (tmp_path / "42" / "cgroup").write_text(
        "12:cpu,cpuacct:/old\n0::/user.slice/app.scope/vibe-app-server-7\n"
    )
    (tmp_path / "43").mkdir()
    (tmp_path / "43" / "cgroup").write_text("12:cpu,cpuacct:/old\n")

    assert cgroup(42, proc=tmp_path) == "/user.slice/app.scope/vibe-app-server-7"
    assert cgroup(43, proc=tmp_path) is None
    assert cgroup(44, proc=tmp_path) is None


def test_a_cgroup_under_another_counts_as_in_it() -> None:
    server = "/user.slice/app.scope/vibe-app-server-7"

    assert in_cgroup(server, server)
    assert in_cgroup(f"{server}/tool", server)
    assert not in_cgroup(f"{server}0", server)
    assert not in_cgroup("/user.slice/app.scope", server)


def _fake_cgroups(tmp_path: Path, own: str) -> tuple[Path, Path]:
    proc = tmp_path / "proc"
    (proc / "self").mkdir(parents=True)
    (proc / "self" / "cgroup").write_text(f"0::{own}\n")
    root = tmp_path / "cgroup"
    parent = root / own.lstrip("/")
    parent.mkdir(parents=True)
    for name in ("cgroup.procs", "cgroup.controllers"):
        (root / name).write_text("")
    (parent / "cgroup.procs").write_text("")
    return proc, root


@pytest.fixture
def on_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_peer_process.sys, "platform", "linux")


@_posix_only
@pytest.mark.usefixtures("on_linux")
def test_the_server_moves_into_a_cgroup_of_its_own(tmp_path: Path) -> None:
    proc, root = _fake_cgroups(tmp_path, "/user.slice/app.scope")
    exited = subprocess.Popen(["/bin/sleep", "0"])
    exited.wait()
    left = root / "user.slice" / "app.scope" / f"vibe-app-server-{exited.pid}"
    left.mkdir()
    starting = root / "user.slice" / "app.scope" / f"vibe-app-server-{os.getppid()}"
    starting.mkdir()

    moved = move_to_own_cgroup(proc=proc, cgroup_root=root)

    own = f"vibe-app-server-{os.getpid()}"
    assert moved == f"/user.slice/app.scope/{own}"
    procs = root / "user.slice" / "app.scope" / own / "cgroup.procs"
    assert procs.read_text() == f"{os.getpid()}\n"
    # An empty cgroup a server that exited left is removed; one a server
    # starting at the same time has not moved into yet stays.
    assert not left.exists()
    assert starting.exists()


@_posix_only
@pytest.mark.usefixtures("on_linux")
def test_a_cgroup_left_under_this_process_s_pid_does_not_stop_the_move(
    tmp_path: Path,
) -> None:
    proc, root = _fake_cgroups(tmp_path, "/user.slice/app.scope")
    own = f"vibe-app-server-{os.getpid()}"
    # An earlier server whose pid this process reuses left its empty cgroup.
    (root / "user.slice" / "app.scope" / own).mkdir()

    moved = move_to_own_cgroup(proc=proc, cgroup_root=root)

    assert moved == f"/user.slice/app.scope/{own}"
    procs = root / "user.slice" / "app.scope" / own / "cgroup.procs"
    assert procs.read_text() == f"{os.getpid()}\n"


@_posix_only
@pytest.mark.skipif(
    sys.platform != "win32" and os.geteuid() == 0, reason="root may write anywhere"
)
@pytest.mark.usefixtures("on_linux")
def test_no_cgroup_of_its_own_under_one_it_may_not_write(tmp_path: Path) -> None:
    proc, root = _fake_cgroups(tmp_path, "/session-3.scope")
    scope = root / "session-3.scope"
    scope.chmod(0o500)
    try:
        assert move_to_own_cgroup(proc=proc, cgroup_root=root) is None
    finally:
        scope.chmod(0o700)
    assert list(scope.iterdir()) == [scope / "cgroup.procs"]


@pytest.mark.usefixtures("on_linux")
def test_no_cgroup_of_its_own_at_the_root_or_on_cgroup_v1(tmp_path: Path) -> None:
    root_proc, root_root = _fake_cgroups(tmp_path / "root", "/")
    v1_proc, v1_root = _fake_cgroups(tmp_path / "v1", "/app.scope")
    (v1_root / "cgroup.controllers").unlink()

    assert move_to_own_cgroup(proc=root_proc, cgroup_root=root_root) is None
    assert move_to_own_cgroup(proc=v1_proc, cgroup_root=v1_root) is None
    assert list((v1_root / "app.scope").iterdir()) == [
        v1_root / "app.scope" / "cgroup.procs"
    ]


@_posix_only
@pytest.mark.usefixtures("host_platform")
def test_the_process_that_connected_is_the_one_at_the_other_end() -> None:
    first, second = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    with first, second, connected_peer(first) as peer:
        assert peer is not None
        assert peer.pid == os.getpid()
        assert peer.is_same()


@_posix_only
@pytest.mark.usefixtures("host_platform")
def test_a_peer_that_exited_is_not_the_process_its_pid_names() -> None:
    """Its pid may name another process by then."""
    # Short, under /tmp: a socket path must fit in 104 bytes on macOS.
    path = Path(tempfile.mkdtemp(prefix="vs-", dir="/tmp")) / "s"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(os.fspath(path))
        listener.listen()
        connect = (
            "import socket, sys; socket.socket(socket.AF_UNIX).connect(sys.argv[1])"
        )
        subprocess.run([sys.executable, "-c", connect, os.fspath(path)], check=True)
        accepted, _ = listener.accept()
    path.unlink()
    path.parent.rmdir()

    with accepted, connected_peer(accepted) as peer:
        assert peer is None or not peer.is_same()


class _NoPidfd:
    """A socket whose ``SO_PEERPIDFD`` fails with ``code``."""

    def __init__(self, code: int) -> None:
        self._code = code

    def getsockopt(self, *_: object) -> int:
        raise OSError(self._code, os.strerror(self._code))


@pytest.mark.parametrize(
    ("code", "falls_back"),
    [(errno.ENOPROTOOPT, True), (errno.EINVAL, False), (errno.ESRCH, False)],
)
@pytest.mark.usefixtures("on_linux")
def test_only_a_kernel_without_pidfds_falls_back_to_the_pid(
    monkeypatch: pytest.MonkeyPatch, code: int, falls_back: bool
) -> None:
    """A newer kernel failing names no peer (it exited): refused, not checked
    by a pid that may have been reused.
    """
    by_pid = _peer_process.ConnectedPeer(4242, lambda: True)
    monkeypatch.setattr(_peer_process, "_linux_peercred_peer", lambda _: by_pid)
    sock = cast(socket.socket, _NoPidfd(code))

    with connected_peer(sock) as peer:
        assert peer is (by_pid if falls_back else None)


def test_a_pidfd_names_no_pid_once_its_process_exited(tmp_path: Path) -> None:
    fdinfo = tmp_path / "self" / "fdinfo"
    fdinfo.mkdir(parents=True)
    (fdinfo / "3").write_text("pos:\t0\nflags:\t02000002\nPid:\t4242\n")
    (fdinfo / "4").write_text("pos:\t0\nPid:\t-1\n")
    (fdinfo / "5").write_text("pos:\t0\nPid:\t0\n")

    assert _peer_process._pidfd_pid(3, proc=tmp_path) == 4242
    assert _peer_process._pidfd_pid(4, proc=tmp_path) is None
    assert _peer_process._pidfd_pid(5, proc=tmp_path) is None
    assert _peer_process._pidfd_pid(6, proc=tmp_path) is None


@_posix_only
@pytest.mark.usefixtures("on_linux")
def test_a_pidfd_s_process_runs_until_the_pidfd_polls_readable() -> None:
    """A pidfd polls readable once its process exits: a pipe stands for one."""
    read, write = os.pipe()
    try:
        assert _peer_process._pidfd_is_running(read)
        os.write(write, b"x")
        assert not _peer_process._pidfd_is_running(read)
    finally:
        os.close(read)
        os.close(write)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux pidfds")
@pytest.mark.usefixtures("host_platform")
def test_a_pidfd_s_process_is_told_without_pidfd_send_signal(
    monkeypatch: pytest.MonkeyPatch, sleeper: subprocess.Popen[bytes]
) -> None:
    """Some CPython builds have no ``signal.pidfd_send_signal``, nor
    ``os.pidfd_open``: the pidfd comes from the syscall when it must.
    """
    monkeypatch.delattr(signal, "pidfd_send_signal", raising=False)
    exit_descriptor = open_posix_exit_descriptor(
        sleeper.pid, allow_linux_syscall_fallback=True
    )
    assert exit_descriptor is not None
    try:
        assert _peer_process._pidfd_is_running(exit_descriptor.fd)
        sleeper.kill()
        sleeper.wait()
        assert not _peer_process._pidfd_is_running(exit_descriptor.fd)
    finally:
        exit_descriptor.close()


class _Handles:
    """Made-up process handles: duplicates are numbered from 10."""

    def __init__(self, *, duplicates: bool = True, exited: bool = False) -> None:
        self.duplicates = duplicates
        self.exited = exited
        self.open: set[int] = set()
        self.closed: list[int] = []

    def calls(self) -> ProcessHandles:
        return ProcessHandles(self._duplicate, self._has_exited, self._close)

    def _duplicate(self, handle: int) -> int:
        if not self.duplicates:
            raise OSError(6, "The handle is invalid")
        own = 10 + len(self.closed) + len(self.open)
        self.open.add(own)
        return own

    def _has_exited(self, handle: int) -> bool:
        assert handle in self.open
        return self.exited

    def _close(self, handle: int) -> None:
        self.open.remove(handle)
        self.closed.append(handle)


def test_a_held_pipe_client_is_its_pid_while_it_runs() -> None:
    handles = _Handles()

    with held_process_peer(4242, 7, handles=handles.calls()) as peer:
        assert peer is not None
        assert peer.pid == 4242
        assert peer.is_same()
        handles.exited = True
        assert not peer.is_same()
    # Its own duplicate, closed; the connection's handle, left alone.
    assert handles.open == set()
    assert handles.closed == [10]


@pytest.mark.parametrize(
    "handles",
    [_Handles(exited=True), _Handles(duplicates=False)],
    ids=["exited", "handle closed"],
)
def test_a_pipe_client_that_exited_or_whose_handle_closed_is_unknown(
    handles: _Handles,
) -> None:
    with held_process_peer(4242, 7, handles=handles.calls()) as peer:
        assert peer is None
    assert handles.open == set()
