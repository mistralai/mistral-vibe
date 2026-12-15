from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import errno
import gc
import os


def snapshot_open_fds(*, collect_garbage: bool = True) -> set[tuple[int, int, int]]:
    if collect_garbage:
        gc.collect()
    for fd_dir in ("/dev/fd", "/proc/self/fd"):
        if os.path.isdir(fd_dir):
            opened = set()
            for name in os.listdir(fd_dir):
                fd = int(name)
                try:
                    info = os.fstat(fd)
                except OSError as error:
                    # listdir includes its own directory FD, which has already closed.
                    if error.errno != errno.EBADF:
                        raise
                else:
                    opened.add((fd, info.st_dev, info.st_ino))
            return opened
    raise AssertionError("No fd directory available on this POSIX host")


def assert_no_new_fds(
    before_fds: set[tuple[int, int, int]], *, collect_garbage: bool = True
) -> None:
    # A baseline FD may close, and its number may be reused by a leaked FD.
    after_fds = snapshot_open_fds(collect_garbage=collect_garbage)
    assert not (leaked := after_fds - before_fds), (
        f"New open FDs (fd, dev, ino): {leaked}"
    )


@contextmanager
def assert_no_fd_leak(*, collect_garbage: bool = True) -> Iterator[None]:
    before_fds = snapshot_open_fds(collect_garbage=collect_garbage)
    yield
    assert_no_new_fds(before_fds, collect_garbage=collect_garbage)
