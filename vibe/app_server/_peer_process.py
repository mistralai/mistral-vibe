"""What the OS says about a process at the other end of a shared app server
connection: which process connected, its parent, its session, its executable
and, on Linux, its cgroup.

macOS reads ``libproc`` (``proc_pidinfo``, ``proc_pidpath``); Linux reads
``/proc``; Windows opens the process (``_win_security``), which has no
session. Every read returns None when the
OS cannot tell (the process is gone, or the platform has no such read): the
caller decides what an unknown means, and the access checks refuse it.

A pid is reused once its process exits, so the checks start from the
connection, not from a pid: :func:`connected_peer` asks the kernel which
process connected (an audit token on macOS, a pidfd on Linux), and tells
whether its pid still names that process once the checks have read it.

Linux also offers a stronger check than the parent chain, which a command
can leave with a double fork: a cgroup. A shared server that may create a
cgroup under its own moves itself there at start, so every process it starts,
and every process those start, stays in it through a double fork or a
``setsid`` (:func:`move_to_own_cgroup`), though not if it moves itself out.
It skips this when it may not (cgroup v1, a cgroup owned by root, a
container's read-only cgroup file system), and only the parent chain and the
session apply.

On Windows, the named pipe names its client's pid
(``GetNamedPipeClientProcessId``), and the server holds a handle to that
process for the connection's life (``_shared_pipe``): the pid cannot be
reused while it is open (:func:`held_process_peer`). The server puts itself
in a job object of its own at start, so every process its sessions start is
in that job: :func:`windows_in_job` tells whether a peer is.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
import contextlib
import ctypes
from dataclasses import dataclass
import errno
import os
from pathlib import Path
import select
import socket
import struct
import sys

_PROC = Path("/proc")
_CGROUP_ROOT = Path("/sys/fs/cgroup")
# More ancestors than any real chain: a longer one is a loop the OS made
# while the walk read it (a parent that exited and whose pid was reused).
_MAX_ANCESTORS = 4096
# The cgroup a shared server moves itself into, under its own: one per
# server process.
_OWN_CGROUP_PREFIX = "vibe-app-server-"

# macOS <sys/proc_info.h>: struct proc_bsdshortinfo, whose second uint32 is
# pbsi_ppid. Unlike the full proc_bsdinfo, it can be read for a process of
# another user, such as the root ``login`` above a terminal's shell.
_PROC_PIDT_SHORTBSDINFO = 13
_PROC_BSDSHORTINFO_SIZE = 64
_PBSI_PPID_OFFSET = 4
_PROC_PIDPATHINFO_MAXSIZE = 4096
# <sys/proc_info.h>: struct proc_uniqidentifierinfo, whose p_idversion is the
# pidversion of the process's audit token.
_PROC_PIDUNIQIDENTIFIERINFO = 17
_PROC_UNIQIDENTIFIERINFO_SIZE = 56
_P_IDVERSION_OFFSET = 32
# <sys/un.h>: the audit token of the process that connected, eight uint32,
# its pid the sixth and its pidversion the eighth.
_SOL_LOCAL = 0
_LOCAL_PEERTOKEN = 0x006
_AUDIT_TOKEN = struct.Struct("=8I")
# Linux 6.5 <asm-generic/socket.h>: a pidfd of the process that connected.
_SO_PEERPIDFD = 77
_UCRED = struct.Struct("=iII")


@dataclass(frozen=True, slots=True)
class FileId:
    """A file as the kernel knows it: two paths to one file compare equal."""

    device: int
    inode: int

    @classmethod
    def of(cls, path: str | os.PathLike[str]) -> FileId | None:
        try:
            status = os.stat(path)
        except OSError:
            return None
        return cls(status.st_dev, status.st_ino)


@dataclass(frozen=True, slots=True)
class ConnectedPeer:
    """The process at the other end of a connection.

    ``pid`` may be reused once the process exits: ``is_same`` tells whether
    it still names the process that connected, so a check that read the OS by
    ``pid`` asks it once done.
    """

    pid: int
    is_same: Callable[[], bool]


@contextlib.contextmanager
def connected_peer(sock: socket.socket) -> Iterator[ConnectedPeer | None]:
    """The process that connected to ``sock``; None when the OS cannot tell,
    or when it has already exited.

    macOS reads the connection's audit token, which names the process as it
    is when read: its pidversion changes when the pid is reused and when the
    process execs another program, so ``is_same`` sees either happen after
    this read, not before it. Linux takes
    a pidfd of the process (``SO_PEERPIDFD``, Linux 6.5), which stays tied to
    it, across an exec too; a kernel that does not know the option gives the
    pid only, and its start time stands for the process from the first read
    on: a pid reused between the connection and that read is not seen.
    """
    if sys.platform == "darwin":
        yield _darwin_connected_peer(sock)
    elif sys.platform.startswith("linux"):
        try:
            pidfd = sock.getsockopt(socket.SOL_SOCKET, _SO_PEERPIDFD)
        except OSError as e:
            # Only a kernel before 6.5 falls back to the weaker pid: on a
            # newer one, an error means the peer cannot be named (it exited).
            no_pidfd = e.errno == errno.ENOPROTOOPT
            yield _linux_peercred_peer(sock) if no_pidfd else None
            return
        try:
            yield _pidfd_peer(pidfd)
        finally:
            os.close(pidfd)
    else:
        yield None


def _darwin_connected_peer(sock: socket.socket) -> ConnectedPeer | None:
    try:
        token = sock.getsockopt(_SOL_LOCAL, _LOCAL_PEERTOKEN, _AUDIT_TOKEN.size)
    except OSError:
        return None
    if len(token) != _AUDIT_TOKEN.size:
        return None
    values = _AUDIT_TOKEN.unpack(token)
    pid, pidversion = values[5], values[7]

    def is_same() -> bool:
        return _darwin_pidversion(pid) == pidversion

    return ConnectedPeer(pid, is_same) if pid > 0 and is_same() else None


def _darwin_pidversion(pid: int) -> int | None:
    info = ctypes.create_string_buffer(_PROC_UNIQIDENTIFIERINFO_SIZE)
    written = _darwin_libproc().proc_pidinfo(
        pid, _PROC_PIDUNIQIDENTIFIERINFO, 0, info, _PROC_UNIQIDENTIFIERINFO_SIZE
    )
    if written != _PROC_UNIQIDENTIFIERINFO_SIZE:
        return None
    # An int32 in the struct, a uint32 in the audit token: compared as bits.
    return int.from_bytes(
        info.raw[_P_IDVERSION_OFFSET : _P_IDVERSION_OFFSET + 4], sys.byteorder
    )


def _pidfd_peer(pidfd: int, *, proc: Path = _PROC) -> ConnectedPeer | None:
    pid = _pidfd_pid(pidfd, proc=proc)
    if pid is None:
        return None

    def is_same() -> bool:
        return _pidfd_is_running(pidfd)

    return ConnectedPeer(pid, is_same) if is_same() else None


def _pidfd_is_running(pidfd: int) -> bool:
    """Whether the pidfd's process still runs: a pidfd polls readable once it
    exits (Linux 5.3, older than ``SO_PEERPIDFD``). Unlike
    ``signal.pidfd_send_signal``, which a CPython built against kernel
    headers without the pidfd syscalls lacks, ``poll`` is always there; any
    event, an invalid descriptor's too, counts as exited.
    """
    if sys.platform != "linux":
        return False
    poller = select.poll()
    try:
        poller.register(pidfd, select.POLLIN)
        return not poller.poll(0)
    except OSError:
        return False


def _pidfd_pid(pidfd: int, *, proc: Path = _PROC) -> int | None:
    """The pid of the pidfd's process in this PID namespace; None once it
    exited (-1), or when it is in another namespace (0).
    """
    try:
        lines = (proc / "self" / "fdinfo" / str(pidfd)).read_text().splitlines()
    except OSError:
        return None
    for line in lines:
        if line.startswith("Pid:"):
            try:
                pid = int(line.removeprefix("Pid:"))
            except ValueError:
                return None
            return pid if pid > 0 else None
    return None


def _linux_peercred_peer(sock: socket.socket) -> ConnectedPeer | None:
    so_peercred = getattr(socket, "SO_PEERCRED", None)
    if so_peercred is None:
        return None
    try:
        pid, _, _ = _UCRED.unpack(
            sock.getsockopt(socket.SOL_SOCKET, so_peercred, _UCRED.size)
        )
    except OSError:
        return None
    started = _linux_start_time(pid)
    if pid <= 0 or started is None:
        return None
    return ConnectedPeer(pid, lambda: _linux_start_time(pid) == started)


def _linux_start_time(pid: int) -> int | None:
    """When ``pid`` started, in clock ticks since boot: with the pid, it names
    one process.
    """
    fields = _linux_stat_fields(pid)
    try:
        return None if fields is None else int(fields[19])
    except (IndexError, ValueError):
        return None


@dataclass(frozen=True, slots=True)
class ProcessHandles:
    """The Win32 calls :func:`held_process_peer` makes on a process handle;
    tests pass fakes.
    """

    duplicate: Callable[[int], int]
    has_exited: Callable[[int], bool]
    close: Callable[[int], None]


def _windows_handles() -> ProcessHandles:
    from vibe.app_server._win_security import (
        close_handle,
        duplicate_handle,
        process_has_exited,
    )

    return ProcessHandles(duplicate_handle, process_has_exited, close_handle)


@contextlib.contextmanager
def held_process_peer(
    pid: int, process: int, *, handles: ProcessHandles | None = None
) -> Iterator[ConnectedPeer | None]:
    """The process ``pid`` that connected to a named pipe, through
    ``process``, a handle to it the server opened when it accepted the
    client and holds until the connection ends; None once it has exited, or
    when that handle is already closed.

    A handle of its own for the check's life: a check that outlives the
    connection (the hello timeout gave up on it) never uses one the
    connection closed. While a handle is open, ``pid`` names that process:
    ``is_same`` only tells whether it is still running.
    """
    calls = handles or _windows_handles()
    try:
        own = calls.duplicate(process)
    except OSError:
        yield None
        return
    try:

        def is_same() -> bool:
            try:
                return not calls.has_exited(own)
            except OSError:
                return False

        yield ConnectedPeer(pid, is_same) if is_same() else None
    finally:
        calls.close(own)


def windows_in_job(pid: int, job: int) -> bool | None:
    """Whether process ``pid`` is in ``job``, or a job nested in it, on
    Windows; None when it cannot be opened or asked.
    """
    from vibe.app_server._win_security import close_handle, open_process, process_in_job

    try:
        process = open_process(pid)
    except OSError:
        return None
    try:
        return process_in_job(process, job)
    except OSError:
        return None
    finally:
        close_handle(process)


def parent_pid(pid: int) -> int | None:
    """The parent of ``pid``; None when it cannot be read."""
    if sys.platform == "darwin":
        return _darwin_parent_pid(pid)
    if sys.platform.startswith("linux"):
        return _linux_parent_pid(pid)
    return None


def is_descendant(
    pid: int, ancestor: int, *, parent: Callable[[int], int | None] = parent_pid
) -> bool | None:
    """Whether ``ancestor`` is ``pid`` or one of its ancestors. None when a
    parent on the way cannot be read: the chain is unknown.
    """
    current = pid
    seen: set[int] = set()
    while current != ancestor:
        # 1 is init or launchd, 0 the kernel: the chain ends there.
        if current <= 1:
            return False
        if current in seen or len(seen) >= _MAX_ANCESTORS:
            return None
        seen.add(current)
        next_parent = parent(current)
        if next_parent is None:
            return None
        current = next_parent
    return True


def session_id(pid: int) -> int | None:
    """The session ``pid`` is in: the pid of the process that made it with
    ``setsid``, which may have exited since. None when it cannot be read; 0
    on Linux when that process is in another PID namespace.
    """
    if pid <= 0 or not hasattr(os, "getsid"):
        return None
    try:
        return os.getsid(pid)
    except OSError:
        return None


def executable(pid: int) -> Path | None:
    """The path of the executable ``pid`` runs; None when it cannot be read."""
    if sys.platform == "darwin":
        return _darwin_executable(pid)
    if sys.platform == "win32":
        return _windows_executable(pid)
    if sys.platform.startswith("linux"):
        try:
            target = os.readlink(_PROC / str(pid) / "exe")
        except OSError:
            return None
        return Path(target.removesuffix(" (deleted)"))
    return None


def executable_id(pid: int) -> FileId | None:
    """The executable ``pid`` runs, as a file; None when it cannot be read.

    On Linux, the file the process runs, even if a path now names another.
    On macOS, the file at the path it was started from, as it is now: a hard
    link or a symlink put there after the exec is taken for the program. On
    Windows, the file at the path of its image as it is now, compared by
    volume serial number and file index: a running image cannot be replaced
    or removed, but it can be renamed, and a file put at its old path
    afterwards is not it. A
    file says which program runs, not who drives it: a process that forks and
    execs a program has the program's file.
    """
    if sys.platform.startswith("linux"):
        return FileId.of(_PROC / str(pid) / "exe")
    path = executable(pid)
    return None if path is None else FileId.of(path)


def cgroup(pid: int | str, *, proc: Path = _PROC) -> str | None:
    """The cgroup v2 path of ``pid`` (``"self"`` for this process), as
    ``/proc/<pid>/cgroup`` gives it; None without cgroup v2.
    """
    try:
        lines = (proc / str(pid) / "cgroup").read_text().splitlines()
    except OSError:
        return None
    for line in lines:
        if line.startswith("0::"):
            return line[len("0::") :] or None
    return None


def in_cgroup(path: str, group: str) -> bool:
    """Whether the cgroup ``path`` is ``group`` or under it."""
    return path == group or path.startswith(group.rstrip("/") + "/")


def move_to_own_cgroup(
    *, proc: Path = _PROC, cgroup_root: Path = _CGROUP_ROOT
) -> str | None:
    """Move this process into a new cgroup under its own, so that every
    process it starts stays in it; the new cgroup's path, or None where it
    may not.

    Only under a cgroup v2 the user may write, never under the root of the
    hierarchy. Empty cgroups earlier servers left there are removed.

    This keeps what leaves the parent chain by daemonizing (``setsid``, a
    double fork, ``nohup``), not a process set on leaving: the parent
    cgroup's ``cgroup.procs`` is writable by the user, so a process of the new
    cgroup may write its own pid there.
    """
    if not sys.platform.startswith("linux"):
        return None
    own = cgroup("self", proc=proc)
    mount = _cgroup2_mount(cgroup_root)
    if own is None or own == "/" or mount is None:
        return None
    parent = mount / own.lstrip("/")
    if not os.access(parent, os.W_OK) or not os.access(
        parent / "cgroup.procs", os.W_OK
    ):
        return None
    _remove_empty_own_cgroups(parent)
    name = f"{_OWN_CGROUP_PREFIX}{os.getpid()}"
    child = parent / name
    try:
        child.mkdir(mode=0o755)
    except OSError:
        return None
    try:
        (child / "cgroup.procs").write_text(f"{os.getpid()}\n")
    except OSError:
        with contextlib.suppress(OSError):
            child.rmdir()
        return None
    return f"{own.rstrip('/')}/{name}"


def _cgroup2_mount(root: Path) -> Path | None:
    """Where cgroup v2 is mounted: the whole hierarchy, or its ``unified``
    part on a hybrid v1 system.
    """
    for candidate in (root, root / "unified"):
        if (candidate / "cgroup.procs").exists() and (
            candidate / "cgroup.controllers"
        ).exists():
            return candidate
    return None


def _remove_empty_own_cgroups(parent: Path) -> None:
    # Only the cgroups of servers that exited: another server starting at the
    # same time has made its cgroup but may not have moved into it yet. One
    # named with this process's pid was left by an earlier server whose pid
    # it reuses: it goes too, or this process could not make its own. A
    # cgroup a process still runs in cannot be removed anyway: rmdir refuses.
    own_pid = os.getpid()
    try:
        children = list(parent.glob(f"{_OWN_CGROUP_PREFIX}*"))
    except OSError:
        return
    for child in children:
        pid = child.name.removeprefix(_OWN_CGROUP_PREFIX)
        if not pid.isdigit() or (int(pid) != own_pid and _is_running(int(pid))):
            continue
        with contextlib.suppress(OSError):
            child.rmdir()


def _is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # Another user's process.
    return True


def _linux_stat_fields(pid: int) -> list[bytes] | None:
    """The fields of ``/proc/<pid>/stat`` after the command, from the state
    on; None when it cannot be read.
    """
    try:
        stat = (_PROC / str(pid) / "stat").read_bytes()
    except OSError:
        return None
    # ``pid (comm) state ppid ...``: comm may hold spaces and parentheses.
    return stat[stat.rfind(b")") + 1 :].split()


def _linux_parent_pid(pid: int) -> int | None:
    fields = _linux_stat_fields(pid)
    try:
        return None if fields is None else int(fields[1])
    except (IndexError, ValueError):
        return None


_libproc: ctypes.CDLL | None = None


def _darwin_libproc() -> ctypes.CDLL:
    global _libproc
    if _libproc is None:
        library = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        library.proc_pidinfo.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint64,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        library.proc_pidinfo.restype = ctypes.c_int
        library.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        library.proc_pidpath.restype = ctypes.c_int
        _libproc = library
    return _libproc


def _darwin_parent_pid(pid: int) -> int | None:
    if pid <= 0:
        return None
    info = ctypes.create_string_buffer(_PROC_BSDSHORTINFO_SIZE)
    written = _darwin_libproc().proc_pidinfo(
        pid, _PROC_PIDT_SHORTBSDINFO, 0, info, _PROC_BSDSHORTINFO_SIZE
    )
    if written != _PROC_BSDSHORTINFO_SIZE:
        return None
    return int.from_bytes(
        info.raw[_PBSI_PPID_OFFSET : _PBSI_PPID_OFFSET + 4], sys.byteorder
    )


def _windows_executable(pid: int) -> Path | None:
    from vibe.app_server._win_security import process_image_path

    try:
        return Path(process_image_path(pid))
    except OSError:
        return None


def _darwin_executable(pid: int) -> Path | None:
    if pid <= 0:
        return None
    path = ctypes.create_string_buffer(_PROC_PIDPATHINFO_MAXSIZE)
    length = _darwin_libproc().proc_pidpath(pid, path, _PROC_PIDPATHINFO_MAXSIZE)
    if length <= 0:
        return None
    return Path(os.fsdecode(path.raw[:length]))


__all__ = [
    "ConnectedPeer",
    "FileId",
    "ProcessHandles",
    "cgroup",
    "connected_peer",
    "executable",
    "executable_id",
    "held_process_peer",
    "in_cgroup",
    "is_descendant",
    "move_to_own_cgroup",
    "parent_pid",
    "session_id",
    "windows_in_job",
]
