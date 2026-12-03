"""Which sessions a live process holds, read from their leases on disk."""

from __future__ import annotations

from collections.abc import Collection, Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import re

from vibe.core.utils.file_lock import acquire_file_lock, release_file_lock

# Reads the leases the Runtime's ``SessionLease`` writes, in
# agents/harness/harness/runtimes/python/.../vibe/_storage.py: active/,
# {id}.lock taken with a file lock under the .registry lock. Change both.
_SESSION_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_LEASES_DIR = "active"
_LEASE_SUFFIX = ".lock"
_REGISTRY = ".registry"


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
        else [item for item in dict.fromkeys(only) if _is_session_id(item)]
    )
    try:
        with _registry_lock(directory, create=False):
            return frozenset(_probe(directory, wanted))
    except OSError:
        return frozenset(_existing_leases(directory, wanted))


def _is_session_id(name: str) -> bool:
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
        and _is_session_id(name.removesuffix(_LEASE_SUFFIX))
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


__all__ = ["held_session_ids", "lease_directory_lock"]
