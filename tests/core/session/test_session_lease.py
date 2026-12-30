from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from typing import Any

import pytest

from mistralai_vibe_local_harness.vibe import HarnessSessionBusyError
from mistralai_vibe_local_harness.vibe._storage import SessionLease
from vibe.core.session import session_lease
from vibe.core.session.session_lease import held_session_ids, lease_directory_lock

HELD = "held-session"

# Holds a lease the Runtime's way, in a process of its own, until stdin closes.
_HOLDER = """
import sys
from pathlib import Path
from mistralai_vibe_local_harness.vibe._storage import SessionLease
leases = [SessionLease(Path(sys.argv[1]), name).acquire() for name in sys.argv[2:]]
print("held", flush=True)
sys.stdin.read()
"""


# Locks byte 0 of each empty file without writing it, until stdin closes.
_EMPTY_HOLDER = """
import os
import sys
files = [open(path, "r+b") for path in sys.argv[1:]]
for file in files:
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
print("held", flush=True)
sys.stdin.read()
"""


@contextmanager
def _held_elsewhere(root: Path, *session_ids: str) -> Iterator[None]:
    with _holding(_HOLDER, str(root), *session_ids):
        yield


@contextmanager
def _empty_held_elsewhere(*paths: Path) -> Iterator[None]:
    with _holding(_EMPTY_HOLDER, *map(str, paths)):
        yield


@contextmanager
def _holding(script: str, *arguments: str) -> Iterator[None]:
    process = subprocess.Popen(
        [sys.executable, "-c", script, *arguments],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "held"
        yield
    finally:
        assert process.stdin is not None
        process.stdin.close()
        process.wait(timeout=30)


_PINNED_NS = 1_000_000 * 1_000_000_000


def _pin_and_snapshot(directory: Path) -> dict[str, tuple[int, int]]:
    """Set every file's mtime, then the folder's, to one fixed past time, then
    read them back.

    Pinned, a later write moves the mtime even when it falls in the clock tick
    the file was made in (15.6 ms on Windows).
    """
    for name in os.listdir(directory):
        os.utime(directory / name, ns=(_PINNED_NS, _PINNED_NS))
    os.utime(directory, ns=(_PINNED_NS, _PINNED_NS))
    return _snapshot(directory)


def _snapshot(directory: Path) -> dict[str, tuple[int, int]]:
    """Each file's mtime and size, read with ``os.stat``, never from the
    listing, and the folder's own under ``"."``.

    On Windows ``DirEntry.stat()`` returns the folder's copy of the times,
    which lags while another process keeps a file it wrote open (the held
    lease) and catches up when anything opens the file, as the probe does:
    read from the listing, a mtime can move with no write. The folder's mtime
    moves when a file is made or removed in it, so it shows one made and
    removed again during the read, which the names alone cannot.
    """
    snapshot: dict[str, tuple[int, int]] = {}
    for name in [*os.listdir(directory), "."]:
        status = os.stat(directory / name)
        snapshot[name] = (status.st_mtime_ns, status.st_size)
    return snapshot


def test_a_lease_held_by_the_runtime_in_another_process_is_seen(tmp_path: Path) -> None:
    """*Prepare*: A lease the Runtime's ``SessionLease`` holds in another
    process, and one it released.
    *Do*: Read the held session ids.
    *Assert*: Only the held one.
    """
    # Prepare
    SessionLease(tmp_path, "released").acquire().release()

    with _held_elsewhere(tmp_path, HELD):
        # Do
        held = held_session_ids(tmp_path)

    # Assert
    assert held == frozenset({HELD})


def test_only_held_leases_count_and_nothing_on_disk_changes(tmp_path: Path) -> None:
    """*Prepare*: A held lease, an unheld leftover, an orphan diagnostic, a
    lease file whose name is no session id, and the registry.
    *Do*: Read the held session ids.
    *Assert*: Only the held one; no file is created, removed or touched.
    """
    # Prepare
    active = tmp_path / "active"
    with _held_elsewhere(tmp_path, HELD):
        (active / "leftover.lock").write_bytes(b"\0")
        (active / "orphan.lock.json").write_text("{}")
        (active / "..bad name.lock").write_bytes(b"\0")
        before = _pin_and_snapshot(active)

        # Do
        held = held_session_ids(tmp_path)
        after = _snapshot(active)

    # Assert
    assert held == frozenset({HELD})
    assert after == before


def test_sessions_read_by_name_leave_every_file_and_the_folder_alone(
    tmp_path: Path,
) -> None:
    """*Prepare*: A held lease, an unheld leftover, a lease file whose name is
    no session id, and the registry.
    *Do*: Read the held session ids by name: those three, one with no lease
    file, and a name that is no session id.
    *Assert*: Only the held one; no file is created, removed or touched, and
    neither is the folder.
    """
    # Prepare
    active = tmp_path / "active"
    with _held_elsewhere(tmp_path, HELD):
        (active / "leftover.lock").write_bytes(b"\0")
        (active / "..bad name.lock").write_bytes(b"\0")
        before = _pin_and_snapshot(active)

        # Do
        held = held_session_ids(
            tmp_path, only=[HELD, "leftover", "..bad name", "missing", "../escape"]
        )
        after = _snapshot(active)

    # Assert
    assert after == before
    assert held == frozenset({HELD})


def test_an_empty_lease_and_an_empty_registry_are_read_without_writing(
    tmp_path: Path,
) -> None:
    """*Prepare*: An empty unheld lease and an empty registry, as a lease
    owner that stopped between making the file and locking it leaves them.
    *Do*: Read every held session id, then that one by name.
    *Assert*: Not held, and both files stay empty and untouched: on Windows
    the lock is taken without writing the byte it covers.
    """
    # Prepare
    active = tmp_path / "active"
    active.mkdir()
    (active / ".registry").write_bytes(b"")
    (active / "empty.lock").write_bytes(b"")
    before = _pin_and_snapshot(active)

    # Do
    every = held_session_ids(tmp_path)
    only = held_session_ids(tmp_path, only={"empty"})
    after = _snapshot(active)

    # Assert
    assert after == before
    assert after[".registry"][1] == after["empty.lock"][1] == 0
    assert every == frozenset()
    assert only == frozenset()


def test_an_empty_lease_locked_elsewhere_is_held(tmp_path: Path) -> None:
    """*Prepare*: An empty lease whose first byte another process locks
    without writing it, and the registry.
    *Do*: Read every held session id, then that one by name.
    *Assert*: Held both times, and nothing on disk changes: a lock past the
    end of an empty file still keeps the reader out.
    """
    # Prepare
    active = tmp_path / "active"
    active.mkdir()
    (active / ".registry").write_bytes(b"\0")
    lease = active / "empty.lock"
    lease.write_bytes(b"")
    with _empty_held_elsewhere(lease):
        before = _pin_and_snapshot(active)

        # Do
        every = held_session_ids(tmp_path)
        only = held_session_ids(tmp_path, only={"empty"})
        after = _snapshot(active)

    # Assert
    assert after == before
    assert every == frozenset({"empty"})
    assert only == frozenset({"empty"})


def test_a_lease_folder_without_a_registry_is_read_without_making_one(
    tmp_path: Path,
) -> None:
    """*Prepare*: A lease folder with an unheld lease and no registry.
    *Do*: Read every held session id, then that one and a missing one by name.
    *Assert*: The lease counts as held, as without its lock no read can tell a
    lease being taken from a free one; no registry is made and nothing on
    disk changes.
    """
    # Prepare
    active = tmp_path / "active"
    active.mkdir()
    (active / "leftover.lock").write_bytes(b"\0")
    before = _pin_and_snapshot(active)

    # Do
    every = held_session_ids(tmp_path)
    only = held_session_ids(tmp_path, only={"leftover", "missing"})
    after = _snapshot(active)

    # Assert
    assert after == before
    assert every == frozenset({"leftover"})
    assert only == frozenset({"leftover"})


def test_a_lease_path_that_cannot_be_opened_counts_as_held(tmp_path: Path) -> None:
    """*Prepare*: A lease path that is a folder, so it cannot be opened.
    *Do*: Read the held session ids, then only that one.
    *Assert*: Held both times: a lease that cannot be probed is never
    treated as free.
    """
    # Prepare
    active = tmp_path / "active"
    active.mkdir()
    (active / "odd.lock").mkdir()

    # Do
    every = held_session_ids(tmp_path)
    only = held_session_ids(tmp_path, only={"odd"})

    # Assert
    assert every == frozenset({"odd"})
    assert only == frozenset({"odd"})


def test_without_a_lease_folder_nothing_is_held_and_nothing_is_made(
    tmp_path: Path,
) -> None:
    """*Prepare*: A store with no ``active`` folder.
    *Do*: Read the held session ids, all of them and some by name.
    *Assert*: None, and no folder was created.
    """
    # Do
    every = held_session_ids(tmp_path)
    only = held_session_ids(tmp_path, only={"a"})

    # Assert
    assert every == frozenset()
    assert only == frozenset()
    assert not (tmp_path / "active").exists()


def test_a_registry_that_cannot_be_opened_counts_every_lease_held(
    tmp_path: Path,
) -> None:
    """*Prepare*: Two unheld leases and a bad name, and a registry that
    cannot be opened (a folder in its place).
    *Do*: Read the held session ids.
    *Assert*: Every lease with a session id name, as held.
    """
    # Prepare
    active = tmp_path / "active"
    active.mkdir()
    (active / ".registry").mkdir()
    for name in ("a.lock", "b.lock", "..bad.lock"):
        (active / name).write_bytes(b"\0")

    # Do
    held = held_session_ids(tmp_path)
    only = held_session_ids(tmp_path, only={"a", "missing"})

    # Assert
    assert held == frozenset({"a", "b"})
    assert only == frozenset({"a"})


def test_one_listing_and_one_probe_per_lease_or_per_named_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Ten unheld leases, listings and lease opens counted.
    *Do*: Read every held session id, then three by name.
    *Assert*: One listing and ten opens; then no listing and three opens.
    """
    # Prepare
    active = tmp_path / "active"
    active.mkdir()
    (active / ".registry").write_bytes(b"\0")
    for index in range(10):
        (active / f"s{index}.lock").write_bytes(b"\0")
    listings: list[str] = []
    opens: list[str] = []
    real_listdir = os.listdir
    real_open = os.open

    def listdir(path: str) -> list[str]:
        listings.append(os.fspath(path))
        return real_listdir(path)

    def counted_open(path: str, flags: int, mode: int = 0o777) -> int:
        if os.fspath(path).endswith(".lock"):
            opens.append(os.path.basename(path))
        return real_open(path, flags, mode)

    monkeypatch.setattr(session_lease.os, "listdir", listdir)
    monkeypatch.setattr(session_lease.os, "open", counted_open)

    # Do
    every = held_session_ids(tmp_path)
    every_cost = (len(listings), len(opens))
    listings.clear()
    opens.clear()
    some = held_session_ids(tmp_path, only={"s1", "s2", "missing"})
    some_cost = (len(listings), len(opens))

    # Assert
    assert every == frozenset()
    assert some == frozenset()
    assert every_cost == (1, 10)
    assert some_cost == (0, 3)


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_the_lease_registry_is_created_owner_only_and_never_touched(
    tmp_path: Path,
) -> None:
    """*Prepare*: A lease folder with no registry yet.
    *Do*: Take the registry lock twice.
    *Assert*: The registry is created owner-only, and the second lock leaves
    its modification time unchanged, for readers polling it.
    """
    # Prepare
    active = tmp_path / "active"
    active.mkdir()
    registry = active / ".registry"

    # Do
    with lease_directory_lock(active):
        pass
    os.utime(registry, (1_000_000, 1_000_000))
    with lease_directory_lock(active):
        pass

    # Assert
    assert stat.S_IMODE(registry.stat().st_mode) & 0o077 == 0
    assert registry.stat().st_mtime == 1_000_000


def test_the_lease_registry_lock_never_creates_the_lease_folder(tmp_path: Path) -> None:
    """*Prepare*: A store with no lease folder.
    *Do*: Take its registry lock.
    *Assert*: Refused as missing, and the folder is still absent.
    """
    # Do
    with pytest.raises(FileNotFoundError), lease_directory_lock(tmp_path / "active"):
        pass

    # Assert
    assert not (tmp_path / "active").exists()


def test_a_session_the_local_runtime_holds_elsewhere_is_refused(tmp_path: Path) -> None:
    """*Prepare*: A lease the local runtime's ``SessionLease`` holds in
    another process.
    *Do*: Take the same lease here, as a target Session's open does.
    *Assert*: Refused, naming the holder's process.
    """
    # Prepare
    with _held_elsewhere(tmp_path, HELD):
        holder = json.loads((tmp_path / "active" / f"{HELD}.lock.json").read_text())

        # Do
        with pytest.raises(session_lease.SessionLeaseBusy) as refused:
            session_lease.SessionLease(tmp_path, HELD).acquire()

    # Assert
    assert refused.value.session_id == HELD
    assert refused.value.process_id == holder["process_id"] != os.getpid()


def test_a_lease_taken_here_refuses_the_local_runtime_until_released(
    tmp_path: Path,
) -> None:
    """*Prepare*: A target Session's lease, taken here.
    *Do*: Take it with the local runtime's ``SessionLease``, before and after
    releasing it.
    *Assert*: Refused with this process named while held; taken once released,
    and the released lease leaves no file.
    """
    # Prepare
    lease = session_lease.SessionLease(tmp_path, HELD).acquire()
    active = tmp_path / "active"
    diagnostic = json.loads((active / f"{HELD}.lock.json").read_text())

    # Do
    with pytest.raises(HarnessSessionBusyError) as refused:
        SessionLease(tmp_path, HELD).acquire()
    lease.release()
    leftovers = sorted(path.name for path in active.iterdir())
    SessionLease(tmp_path, HELD).acquire().release()

    # Assert
    assert refused.value.details == {"session_id": HELD, "process_id": os.getpid()}
    assert diagnostic["session_id"] == HELD
    assert diagnostic["lease_version"] == 1
    assert leftovers == [".registry"]


def test_a_sweep_keeps_held_leases_and_drops_what_no_process_holds(
    tmp_path: Path,
) -> None:
    """*Prepare*: A lease the local runtime holds in another process, and the
    files of a killed holder.
    *Do*: Sweep the leases.
    *Assert*: The held one, with its process, is kept and reported; the dead
    holder's files are gone.
    """
    # Prepare
    active = tmp_path / "active"
    with _held_elsewhere(tmp_path, HELD):
        (active / "killed.lock").write_bytes(b"")
        (active / "killed.lock.json").write_text('{"process_id": 7}')
        holder = json.loads((active / f"{HELD}.lock.json").read_text())

        # Do
        held = session_lease.sweep_session_leases(tmp_path)
        left = sorted(path.name for path in active.iterdir())

    # Assert
    assert held == {HELD: holder["process_id"]}
    assert left == [".registry", f"{HELD}.lock", f"{HELD}.lock.json"]


class _TrackingOs:
    """Delegates to ``os`` but records the files ``fdopen`` returns."""

    def __init__(self) -> None:
        self.files: list[Any] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(os, name)

    def fdopen(self, descriptor: int, mode: str) -> Any:
        file = os.fdopen(descriptor, mode)
        self.files.append(file)
        return file


def test_a_registry_lock_failure_closes_its_descriptor_and_holds_no_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A lease folder whose registry lock acquisition fails, with
    the folder's file opens tracked.
    *Do*: Take the registry lock, then take it again for real.
    *Assert*: The failure propagates as BlockingIOError, the failed attempt
    closed its descriptor, and the second lock succeeds: a timed-out wait
    leaves no descriptor behind and no lock held.
    """
    # Prepare
    active = tmp_path / "active"
    active.mkdir()
    tracking = _TrackingOs()
    monkeypatch.setattr(session_lease, "os", tracking)
    real_acquire = session_lease.acquire_file_lock

    def refused(file: Any, *, blocking: bool = False, shared: bool = False) -> None:
        raise BlockingIOError

    monkeypatch.setattr(session_lease, "acquire_file_lock", refused)

    # Do
    with pytest.raises(BlockingIOError), lease_directory_lock(active):
        pass

    # Assert
    assert len(tracking.files) == 1
    assert tracking.files[0].closed

    # Do
    monkeypatch.setattr(session_lease, "acquire_file_lock", real_acquire)
    with lease_directory_lock(active):
        pass


def test_release_closes_file_and_releases_lock_when_directory_lock_hits_emfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: An acquired target Session lease, with ``lease_directory_lock``
    failing with ``EMFILE`` during release.
    *Do*: Release the lease, then re-acquire the same session once directory
    locking works again.
    *Assert*: ``EMFILE`` propagates, the lease's descriptor is closed and its
    OS lock is released, the lock files stay on disk (never unlinked outside
    the directory lock), and a subsequent acquire succeeds.
    """
    # Prepare
    lease = session_lease.SessionLease(tmp_path, HELD).acquire()
    lock_file = lease._file
    assert lock_file is not None
    assert not lock_file.closed
    active = tmp_path / "active"
    real_dir_lock = session_lease.lease_directory_lock

    @contextmanager
    def failing_dir_lock(_directory: Path) -> Iterator[None]:
        raise OSError(errno.EMFILE, "Too many open files")
        yield

    monkeypatch.setattr(session_lease, "lease_directory_lock", failing_dir_lock)

    # Do
    with pytest.raises(OSError) as caught:
        lease.release()

    # Assert
    assert caught.value.errno == errno.EMFILE
    assert not lease.held
    assert lock_file.closed
    assert (active / f"{HELD}.lock").exists()
    assert (active / f"{HELD}.lock.json").exists()

    # OS lock is released: another acquire (and held_session_ids) sees it free.
    monkeypatch.setattr(session_lease, "lease_directory_lock", real_dir_lock)
    assert held_session_ids(tmp_path) == frozenset()
    SessionLease(tmp_path, HELD).acquire().release()


def test_acquire_closes_file_when_acquire_file_lock_raises_non_blocking_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A lease acquire whose ``acquire_file_lock`` fails with a
    non-``BlockingIOError`` ``OSError`` on the lease file.
    *Do*: Acquire the lease.
    *Assert*: The ``OSError`` propagates, the opened lease descriptor is closed,
    and the lease is not marked held.
    """
    # Prepare
    opened: list[Any] = []
    real_open = Path.open

    def tracking_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        handle = real_open(self, *args, **kwargs)
        if self.name == f"{HELD}.lock":
            opened.append(handle)
        return handle

    real_acquire = session_lease.acquire_file_lock

    def fail_on_lease_file(
        file: Any, *, blocking: bool = False, shared: bool = False
    ) -> None:
        if file in opened:
            raise OSError(errno.ENOLCK, "No locks available")
        real_acquire(file, blocking=blocking, shared=shared)

    monkeypatch.setattr(Path, "open", tracking_open)
    monkeypatch.setattr(session_lease, "acquire_file_lock", fail_on_lease_file)
    lease = session_lease.SessionLease(tmp_path, HELD)

    # Do
    with pytest.raises(OSError) as caught:
        lease.acquire()

    # Assert
    assert caught.value.errno == errno.ENOLCK
    assert not lease.held
    assert len(opened) == 1
    assert opened[0].closed
