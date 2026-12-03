from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

import vibe.core.utils.file_lock as file_lock_module
from vibe.core.utils.file_lock import (
    acquire_file_lock,
    async_file_lock,
    release_file_lock,
)

# Holds the lock on each file with acquire_file_lock, in a process of its own,
# until stdin closes, then releases it: Windows may drop a dead process's lock
# only some time after it exits.
_HOLDER = """
import sys
from vibe.core.utils.file_lock import acquire_file_lock, release_file_lock
files = [open(path, "a+b") for path in sys.argv[1:]]
for file in files:
    acquire_file_lock(file)
print("held", flush=True)
sys.stdin.read()
for file in files:
    release_file_lock(file)
    file.close()
"""

# Tries the lock once with acquire_file_lock; exits 3 when another holds it.
_PROBE = """
import sys
from vibe.core.utils.file_lock import acquire_file_lock
with open(sys.argv[1], "a+b") as file:
    try:
        acquire_file_lock(file)
    except BlockingIOError:
        sys.exit(3)
"""

_PINNED_NS = 1_000_000 * 1_000_000_000


@contextmanager
def _held_elsewhere(*paths: Path) -> Iterator[None]:
    process = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, *map(str, paths)],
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


def _empty_and_pinned(path: Path) -> tuple[int, int]:
    """Make ``path`` an empty file with a fixed past mtime, and read both back.

    Pinned, a write moves the mtime even within the clock tick the file was
    made in (15.6 ms on Windows).
    """
    path.write_bytes(b"")
    os.utime(path, ns=(_PINNED_NS, _PINNED_NS))
    return _size_and_mtime(path)


def _size_and_mtime(path: Path) -> tuple[int, int]:
    status = os.stat(path)
    return status.st_size, status.st_mtime_ns


@pytest.mark.parametrize(("blocking", "expected_mode"), [(False, 2), (True, 1)])
def test_windows_locking_uses_a_one_byte_region(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, blocking: bool, expected_mode: int
) -> None:
    calls: list[tuple[int, int]] = []
    fake_msvcrt = SimpleNamespace(
        LK_LOCK=1,
        LK_NBLCK=2,
        LK_UNLCK=0,
        locking=lambda _descriptor, mode, length: calls.append((mode, length)),
    )
    monkeypatch.setattr(file_lock_module, "_is_windows", lambda: True)
    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)
    path = tmp_path / "lease.lock"

    with path.open("w+b") as file:
        file_lock_module.acquire_file_lock(file, blocking=blocking)
        file_lock_module.release_file_lock(file)

    assert calls == [(expected_mode, 1), (fake_msvcrt.LK_UNLCK, 1)]
    assert path.read_bytes() == b""


@pytest.mark.parametrize("blocking", [False, True])
def test_locking_an_empty_file_never_writes_it(tmp_path: Path, blocking: bool) -> None:
    """*Prepare*: An empty lock file with a pinned mtime.
    *Do*: Lock it, then release it, with the platform's own lock.
    *Assert*: Still empty, mtime unchanged: on Windows the lock covers a byte
    past the end, which needs no byte written first.
    """
    # Prepare
    path = tmp_path / "empty.lock"
    before = _empty_and_pinned(path)

    # Do
    with path.open("a+b") as file:
        acquire_file_lock(file, blocking=blocking)
        held = _size_and_mtime(path)
        release_file_lock(file)

    # Assert
    assert held == before
    assert _size_and_mtime(path) == before


def test_a_lock_on_an_empty_file_keeps_another_process_out(tmp_path: Path) -> None:
    """*Prepare*: An empty lock file another process locks with
    ``acquire_file_lock``.
    *Do*: Try to lock it here while it holds it, then once it let go.
    *Assert*: Refused while held, taken after, and the file stays empty
    throughout: an empty lock file still excludes on every platform.
    """
    # Prepare
    path = tmp_path / "empty.lock"
    before = _empty_and_pinned(path)

    with path.open("a+b") as file:
        with _held_elsewhere(path):
            # Do
            with pytest.raises(BlockingIOError):
                acquire_file_lock(file)
            while_held = _size_and_mtime(path)

        acquire_file_lock(file)
        release_file_lock(file)

    # Assert
    assert while_held == before
    assert _size_and_mtime(path) == before


def test_another_process_cannot_lock_an_empty_file_held_here(tmp_path: Path) -> None:
    """*Prepare*: An empty lock file this process locks.
    *Do*: Have another process try to lock it with ``acquire_file_lock``,
    then release it here and let it try again.
    *Assert*: The other process is refused while it is held here, takes it
    after, and the file stays empty throughout.
    """
    # Prepare
    path = tmp_path / "empty.lock"
    before = _empty_and_pinned(path)
    probe = [sys.executable, "-c", _PROBE, str(path)]

    # Do
    with path.open("a+b") as file:
        acquire_file_lock(file)
        while_held = subprocess.run(probe, timeout=60).returncode
        release_file_lock(file)
    after_release = subprocess.run(probe, timeout=60).returncode

    # Assert
    assert while_held == 3
    assert after_release == 0
    assert _size_and_mtime(path) == before


@pytest.mark.asyncio
async def test_async_file_lock_times_out_while_another_holder_keeps_it(
    tmp_path: Path,
) -> None:
    path = tmp_path / "nested" / "config.lock"

    async with async_file_lock(path, timeout=1):
        with pytest.raises(TimeoutError):
            async with async_file_lock(path, timeout=0.05):
                pass

    async with async_file_lock(path, timeout=0.05):
        pass


@pytest.mark.asyncio
async def test_async_file_lock_serializes_holders(tmp_path: Path) -> None:
    path = tmp_path / "config.lock"
    order: list[str] = []

    async def hold(name: str) -> None:
        async with async_file_lock(path, timeout=5):
            order.append(f"{name} in")
            await asyncio.sleep(0.02)
            order.append(f"{name} out")

    await asyncio.gather(hold("a"), hold("b"))

    assert order in (
        ["a in", "a out", "b in", "b out"],
        ["b in", "b out", "a in", "a out"],
    )


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no shared lock")
def test_shared_locks_coexist_and_exclude_an_exclusive_one(tmp_path: Path) -> None:
    """*Prepare*: A lock file held shared here.
    *Do*: Take it shared from a second handle, then try it exclusive from a
    third; release both shared holds and try exclusive again.
    *Assert*: The second shared hold is granted, exclusive is refused while
    any shared hold remains and granted once they are all released.
    """
    # Prepare
    path = tmp_path / "template.lock"
    with (
        path.open("a+b") as first,
        path.open("a+b") as second,
        path.open("a+b") as exclusive,
    ):
        acquire_file_lock(first, shared=True)

        # Do
        acquire_file_lock(second, shared=True)
        with pytest.raises(BlockingIOError):
            acquire_file_lock(exclusive)
        release_file_lock(first)
        with pytest.raises(BlockingIOError):
            acquire_file_lock(exclusive)
        release_file_lock(second)

        # Assert
        acquire_file_lock(exclusive)
        with pytest.raises(BlockingIOError):
            acquire_file_lock(first, shared=True)
        release_file_lock(exclusive)
