from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
import os
from pathlib import Path
from typing import Any, BinaryIO, cast

__all__ = ["exclusive_file_lock", "sibling_lock_path"]


def sibling_lock_path(path: Path) -> Path:
    """Return the hidden sibling lock-file path for ``path``."""
    return path.with_name(f".{path.name}.lock")


@contextmanager
def exclusive_file_lock(path: Path) -> Generator[None]:
    """Hold a blocking cross-process lock on a hidden sibling of ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = sibling_lock_path(path).open("a+b")
    try:
        _acquire(lock_file)
    except BaseException:
        lock_file.close()
        raise
    try:
        yield
    finally:
        _release(lock_file)
        lock_file.close()


def _acquire(file: BinaryIO) -> None:
    if os.name == "nt":
        msvcrt = cast(Any, __import__("msvcrt"))
        # Keep the byte, unlike acquire_file_lock: Vibe up to 3.2.0 writes it
        # here without catching the PermissionError a write into byte 0 that
        # another handle locks raises, so an empty file another process locks
        # would make it fail instead of wait.
        descriptor = file.fileno()
        try:
            if os.fstat(descriptor).st_size == 0:
                os.write(descriptor, b"\0")
        except PermissionError:
            # Another handle locked byte 0 between the size check and the
            # write (append is seek-then-write); the lock call below waits.
            pass
        os.lseek(descriptor, 0, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_LOCK, 1)
        return
    import fcntl

    fcntl.flock(file.fileno(), fcntl.LOCK_EX)


def _release(file: BinaryIO) -> None:
    if os.name == "nt":
        msvcrt = cast(Any, __import__("msvcrt"))
        os.lseek(file.fileno(), 0, os.SEEK_SET)
        msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(file.fileno(), fcntl.LOCK_UN)
