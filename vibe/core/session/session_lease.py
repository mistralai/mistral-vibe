"""Which sessions a live process holds, read from their leases on disk, and
the leases a target Session's process takes.
"""

from __future__ import annotations

from collections.abc import Collection, Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
from typing import Any, Self

from vibe.core.utils.file_lock import acquire_file_lock, release_file_lock
from vibe.utils.platform import PRIVATE_DIRECTORY_MODE

# The leases of the local runtime's ``SessionLease``, in
# agents/harness/harness/runtimes/python/.../vibe/_storage.py, which local
# Sessions take: active/, {id}.lock taken with a file lock under the .registry
# lock, and {id}.lock.json naming the holder. ``SessionLease`` here takes the
# same leases for target Sessions, so both exclude each other. Change both.
_SESSION_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_LEASES_DIR = "active"
_LEASE_SUFFIX = ".lock"
_DIAGNOSTIC_SUFFIX = ".lock.json"
_REGISTRY = ".registry"
# The lease folders this process swept on its first acquire there.
_SWEPT: set[Path] = set()


@contextmanager
def lease_directory_lock(directory: Path) -> Iterator[None]:
    """Hold ``directory``'s registry lock, the one lease owners acquire and
    release under; for writers, as it may write. Creates the registry file
    when missing, but never writes one that exists, so its mtime stays
    unchanged for readers polling it; never creates ``directory`` itself.
    Raises ``FileNotFoundError`` when it is missing.
    """
    with _registry_lock(directory, create=True):
        yield


@contextmanager
def _registry_lock(directory: Path, *, create: bool) -> Iterator[None]:
    """With ``create``, makes a missing registry. Without it, writes nothing:
    a missing registry raises ``FileNotFoundError``.
    """
    flags = os.O_RDWR | getattr(os, "O_BINARY", 0) | (os.O_CREAT if create else 0)
    file = os.fdopen(os.open(directory / _REGISTRY, flags, 0o600), "r+b")
    try:
        acquire_file_lock(file, blocking=True)
    except BaseException:
        file.close()
        raise
    try:
        yield
    finally:
        try:
            release_file_lock(file)
        finally:
            file.close()


def held_session_ids(
    root: Path, *, only: Collection[str] | None = None
) -> frozenset[str]:
    """The sessions of the store at ``root`` whose lease a live process holds;
    with ``only``, just those of them, without listing the lease folder.

    One pass under the registry lock, taken blocking, trying each lease file
    without blocking, as the Runtime's ``session_is_live`` does for one. It
    never creates, deletes or writes a file, so it cannot make an open fail
    or let a second owner in, and the lease folder stays as it was. Fails
    toward held, so a session in use is never treated as closed: a lease
    that exists but cannot be opened or locked is held, and when the
    registry is missing or cannot be opened every lease file is (also when
    its blocking lock gives up, which only Windows does, after about ten
    seconds).
    No lease folder means no session is held; names that are no session id
    are ignored.
    """
    directory = root / _LEASES_DIR
    wanted = (
        None
        if only is None
        else [item for item in dict.fromkeys(only) if is_session_id(item)]
    )
    try:
        with _registry_lock(directory, create=False):
            return frozenset(_probe(directory, wanted))
    except OSError:
        return frozenset(_existing_leases(directory, wanted))


def is_session_id(name: str) -> bool:
    return _SESSION_ID_PATTERN.fullmatch(name) is not None


def _lease_names(directory: str) -> list[str]:
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    return [
        name.removesuffix(_LEASE_SUFFIX)
        for name in names
        if name.endswith(_LEASE_SUFFIX)
        and is_session_id(name.removesuffix(_LEASE_SUFFIX))
    ]


def _existing_leases(directory: Path, wanted: list[str] | None) -> set[str]:
    folder = os.fspath(directory)
    if wanted is None:
        return set(_lease_names(folder))
    return {
        session_id
        for session_id in wanted
        if os.path.lexists(os.path.join(folder, session_id + _LEASE_SUFFIX))
    }


def _probe(directory: Path, wanted: list[str] | None) -> set[str]:
    # Plain strings and raw descriptors: a read probes every lease, and the
    # pathlib and buffering overhead per file was most of a read's time.
    folder = os.fspath(directory)
    session_ids = _lease_names(folder) if wanted is None else wanted
    flags = os.O_RDWR | getattr(os, "O_BINARY", 0)
    held: set[str] = set()
    for session_id in session_ids:
        try:
            descriptor = os.open(
                os.path.join(folder, session_id + _LEASE_SUFFIX), flags
            )
        except FileNotFoundError:
            continue
        except OSError:
            # A folder in its place, or access denied: held, the safe side.
            held.add(session_id)
            continue
        with os.fdopen(descriptor, "r+b", buffering=0) as file:
            try:
                acquire_file_lock(file)
            except OSError:
                held.add(session_id)
                continue
            release_file_lock(file)
    return held


class SessionLeaseBusy(Exception):
    """Another holder, ``process_id`` when it named itself, holds the lease."""

    def __init__(self, session_id: str, process_id: int | None) -> None:
        super().__init__(f"Session is already open: {session_id}")
        self.session_id = session_id
        self.process_id = process_id


class SessionLease:
    """The lease of one session in the store at ``root``, as the local
    runtime's ``SessionLease`` takes it: a process that holds it alone opens
    the session.
    """

    def __init__(self, root: Path, session_id: str) -> None:
        if not is_session_id(session_id):
            raise ValueError(f"invalid session ID: {session_id!r}")
        self._root = root
        self._path = root / _LEASES_DIR / f"{session_id}{_LEASE_SUFFIX}"
        self._diagnostic_path = root / _LEASES_DIR / f"{session_id}{_DIAGNOSTIC_SUFFIX}"
        self._session_id = session_id
        self._file: Any | None = None

    @property
    def held(self) -> bool:
        return self._file is not None

    def acquire(self) -> Self:
        """Take the lease; raises ``SessionLeaseBusy`` when another holds it."""
        if self._file is not None:
            raise RuntimeError("session lease is already acquired")
        for path in (self._root, self._path.parent):
            if path.is_symlink():
                raise ValueError(f"stored path cannot be a symbolic link: {path}")
        self._path.parent.mkdir(
            mode=PRIVATE_DIRECTORY_MODE, parents=True, exist_ok=True
        )
        with lease_directory_lock(self._path.parent):
            _sweep_once(self._path.parent)
            self._path.touch(mode=0o600, exist_ok=True)
            file = self._path.open("a+b")
            try:
                acquire_file_lock(file)
            except BlockingIOError as exc:
                file.close()
                raise SessionLeaseBusy(
                    self._session_id, _holder_process_id(self._diagnostic_path)
                ) from exc
            except BaseException:
                file.close()
                raise
            try:
                diagnostic = {
                    "acquired_at": (
                        datetime.now(UTC).isoformat(timespec="milliseconds")
                    ).replace("+00:00", "Z"),
                    "lease_version": 1,
                    "process_id": os.getpid(),
                    "session_id": self._session_id,
                }
                # Beside the lock, not inside it: Windows byte-range locks make
                # the lock file unreadable while held. Readers tolerate a torn
                # read during acquire.
                self._diagnostic_path.touch(mode=0o600, exist_ok=True)
                with self._diagnostic_path.open("wb") as diagnostic_file:
                    diagnostic_file.write(
                        json.dumps(
                            diagnostic, sort_keys=True, separators=(",", ":")
                        ).encode()
                        + b"\n"
                    )
                    diagnostic_file.flush()
                    os.fsync(diagnostic_file.fileno())
            except BaseException:
                # A lease that cannot name its holder is not taken: undo the
                # lock so the caller can retry. Closing the file releases the
                # lock on every platform, even when the unlock fails.
                try:
                    release_file_lock(file)
                finally:
                    file.close()
                with suppress(OSError):
                    self._path.unlink(missing_ok=True)
                raise
            self._file = file
        return self

    def release(self) -> None:
        if self._file is None:
            return
        file, self._file = self._file, None
        try:
            with lease_directory_lock(self._path.parent):
                try:
                    release_file_lock(file)
                finally:
                    file.close()
                # A reader can hold either file open on Windows and make the
                # unlink fail; the next acquire reuses what is left.
                with suppress(OSError):
                    self._path.unlink(missing_ok=True)
                with suppress(OSError):
                    self._diagnostic_path.unlink(missing_ok=True)
        finally:
            if not file.closed:
                file.close()

    def __enter__(self) -> Self:
        return self.acquire()

    def __exit__(self, *_exc: object) -> None:
        self.release()


def sweep_session_leases(root: Path) -> dict[str, int | None]:
    """Map each held session of the store at ``root`` to its holder's process
    ID, deleting the lease files no live process holds.
    """
    directory = root / _LEASES_DIR
    if not directory.is_dir():
        return {}
    with lease_directory_lock(directory):
        return _sweep(directory)


def _sweep_once(directory: Path) -> None:
    # Only sweeps delete a killed process's leases: each process sweeps a
    # folder on its first acquire there.
    if directory in _SWEPT:
        return
    _SWEPT.add(directory)
    with suppress(OSError):
        _sweep(directory)


def _sweep(directory: Path) -> dict[str, int | None]:
    # The caller holds the registry lock, so an unheld file stays unheld.
    names = [entry.name for entry in os.scandir(directory)]
    held = {
        session_id: _holder_process_id(directory / f"{session_id}{_DIAGNOSTIC_SUFFIX}")
        for name in names
        if name.endswith(_LEASE_SUFFIX)
        and (session_id := _lease_file_session_id(name)) is not None
        and _is_held(directory / name)
    }
    for name in names:
        session_id = _lease_file_session_id(name)
        if session_id is None or session_id in held:
            continue
        with suppress(OSError):
            (directory / name).unlink(missing_ok=True)
    return held


def _lease_file_session_id(name: str) -> str | None:
    for suffix in (_DIAGNOSTIC_SUFFIX, _LEASE_SUFFIX):
        if name.endswith(suffix):
            session_id = name.removesuffix(suffix)
            return session_id if is_session_id(session_id) else None
    return None


def _is_held(path: Path) -> bool:
    # Errors count as held: deleting a held lease file would let a second
    # owner in.
    try:
        file = path.open("r+b")
    except FileNotFoundError:
        return False
    except OSError:
        return True
    with file:
        try:
            acquire_file_lock(file)
        except OSError:
            return True
        with suppress(OSError):
            release_file_lock(file)
    return False


def _holder_process_id(diagnostic_path: Path) -> int | None:
    try:
        diagnostic = json.loads(diagnostic_path.read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(diagnostic, dict):
        return None
    process_id = diagnostic.get("process_id")
    if isinstance(process_id, bool) or not isinstance(process_id, int):
        return None
    return process_id if process_id > 0 else None


__all__ = [
    "SessionLease",
    "SessionLeaseBusy",
    "held_session_ids",
    "is_session_id",
    "lease_directory_lock",
    "sweep_session_leases",
]
