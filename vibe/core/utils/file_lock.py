from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
import errno
import hashlib
import os
from pathlib import Path
import random
import time
from typing import Any, cast

from vibe.core.paths._vibe_home import VIBE_HOME

_POLL_SECONDS = 0.005

# msvcrt.LK_LOCK is not a blocking OS lock: the Windows CRT repeats the same
# non-blocking LockFileEx ten times, sleeping a full second between attempts,
# then reports EDEADLOCK. Processes that lose a race therefore all sleep and
# wake together, compete again, and can exhaust their attempts while the lock
# is free most of the time. Blocking acquisition instead repeats LK_NBLCK —
# one immediate attempt at the same exclusive byte-range lock — on a short,
# jittered interval inside the same overall budget, so a waiter gets far more
# chances at a briefly free lock without waiting longer overall.
# The local runtime's lease registry lock in the Harness ``_storage.py``
# keeps the same loop over the same on-disk protocol; change both.
_WINDOWS_LOCK_RETRY_INTERVAL_SECONDS = 0.025
_WINDOWS_LOCK_RETRY_JITTER_SECONDS = 0.025
_WINDOWS_LOCK_TIMEOUT_SECONDS = 10.0
# The errnos the Windows CRT reports for a held byte range: EACCES maps the
# ERROR_LOCK_VIOLATION a single LK_NBLCK attempt returns, and 36 (EDEADLOCK)
# is what LK_LOCK reports once its ten attempts are exhausted. Written as the
# Windows values so simulated-Windows tests see them on any host. Every caller
# opens the lock file read-write, where the CRT reports a held byte range as
# EACCES; a rarer access failure would be retried too, as LK_LOCK retried
# every failure. EBADF and EINVAL are not contention and are not retried.
_WINDOWS_LOCK_CONTENTION_ERRNOS = frozenset({errno.EACCES, 36})


def acquire_file_lock(
    file: Any, *, blocking: bool = False, shared: bool = False
) -> None:
    """Take an exclusive OS lock on an open file; raise BlockingIOError when held.

    *shared* takes a POSIX shared lock instead, which other shared holders
    can take at the same time and an exclusive one excludes. Windows has no
    shared lock, so there it stays exclusive.

    Never writes the file. On Windows the lock covers its first byte, past
    the end of an empty file, which Windows allows and which conflicts with
    another handle's lock on that byte all the same. POSIX locks the whole
    file.

    On Windows a blocking acquisition retries the single-attempt lock on a
    short jittered interval within a ten-second budget (see
    ``_acquire_windows_lock_blocking``); a non-blocking one makes exactly one
    attempt, on every platform.
    """
    if _is_windows():
        msvcrt = cast(Any, __import__("msvcrt"))
        if blocking:
            _acquire_windows_lock_blocking(file, msvcrt)
            return

        # Raw lseek: the lock starts at the descriptor's position.
        os.lseek(file.fileno(), 0, os.SEEK_SET)
        try:
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise BlockingIOError from exc
        return
    import fcntl

    try:
        operation = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        if not blocking:
            operation |= fcntl.LOCK_NB
        fcntl.flock(file.fileno(), operation)
    except OSError as exc:
        raise BlockingIOError from exc


def _acquire_windows_lock_blocking(file: Any, msvcrt: Any) -> None:
    """Take the Windows byte-range lock, retrying brief contention.

    Raises BlockingIOError, chained from the CRT error, when the lock stays
    held past the retry budget or when the failure is not contention.
    """
    deadline = time.monotonic() + _WINDOWS_LOCK_TIMEOUT_SECONDS
    while True:
        # Raw lseek: the lock starts at the descriptor's position.
        os.lseek(file.fileno(), 0, os.SEEK_SET)
        try:
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError as exc:
            now = time.monotonic()
            if exc.errno not in _WINDOWS_LOCK_CONTENTION_ERRNOS or now >= deadline:
                raise BlockingIOError from exc
            time.sleep(
                min(
                    _WINDOWS_LOCK_RETRY_INTERVAL_SECONDS
                    + random.uniform(0.0, _WINDOWS_LOCK_RETRY_JITTER_SECONDS),
                    deadline - now,
                )
            )


def release_file_lock(file: Any) -> None:
    if _is_windows():
        msvcrt = cast(Any, __import__("msvcrt"))

        # Raw lseek, matching acquire_file_lock.
        os.lseek(file.fileno(), 0, os.SEEK_SET)
        msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(file.fileno(), fcntl.LOCK_UN)


@asynccontextmanager
async def async_file_lock(path: Path, *, timeout: float) -> AsyncIterator[None]:
    """Hold an exclusive lock on *path*; raises TimeoutError past *timeout*."""
    # The file stays on release: unlinking it would let two lockers hold different inodes.
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as file:
        deadline = time.monotonic() + timeout
        while True:
            try:
                acquire_file_lock(file)
                break
            except BlockingIOError as exc:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"Timed out waiting for {path}") from exc
                await asyncio.sleep(_POLL_SECONDS)
        try:
            yield
        finally:
            release_file_lock(file)


def lock_path_for(path: Path, kind: str) -> Path:
    """Where Vibe keeps the lock guarding *path*: under its home, never beside the file, since a project's ``.vibe/`` sits in its repository."""
    key = os.path.normcase(str(path.resolve()))
    digest = hashlib.sha256(key.encode()).hexdigest()[:32]
    return VIBE_HOME.path / "locks" / kind / f"{digest}.lock"


@contextmanager
def file_lock(path: Path, *, timeout: float) -> Iterator[None]:
    """Hold an exclusive lock on *path*, blocking the thread; raises TimeoutError past *timeout*."""
    # The file stays on release: unlinking it would let two lockers hold different inodes.
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as file:
        deadline = time.monotonic() + timeout
        while True:
            try:
                acquire_file_lock(file)
                break
            except BlockingIOError as exc:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"Timed out waiting for {path}") from exc
                time.sleep(_POLL_SECONDS)
        try:
            yield
        finally:
            release_file_lock(file)


def _is_windows() -> bool:
    return os.name == "nt"


__all__ = [
    "acquire_file_lock",
    "async_file_lock",
    "file_lock",
    "lock_path_for",
    "release_file_lock",
]
