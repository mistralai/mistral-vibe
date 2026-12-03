from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
import hashlib
import os
from pathlib import Path
import time
from typing import Any, cast

from vibe.core.paths._vibe_home import VIBE_HOME

_POLL_SECONDS = 0.005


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
    """
    if _is_windows():
        msvcrt = cast(Any, __import__("msvcrt"))

        # Raw lseek: the lock starts at the descriptor's position.
        os.lseek(file.fileno(), 0, os.SEEK_SET)
        try:
            mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
            msvcrt.locking(file.fileno(), mode, 1)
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
