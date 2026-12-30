from __future__ import annotations

import asyncio
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
import errno
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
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


@pytest.mark.parametrize("blocking", [False, True])
def test_windows_locking_uses_a_one_byte_region(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, blocking: bool
) -> None:
    """Both modes lock the same one-byte region with a single non-blocking
    attempt while the lock is free; blocking retries only past contention.
    """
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

    assert calls == [(fake_msvcrt.LK_NBLCK, 1), (fake_msvcrt.LK_UNLCK, 1)]
    assert path.read_bytes() == b""


# The msvcrt locking mode values, as Windows defines them.
_LK_UNLCK, _LK_LOCK, _LK_NBLCK = 0, 1, 2


class _FakeClock:
    """A monotonic clock that only moves when the code under test sleeps."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class _InterruptingClock(_FakeClock):
    def sleep(self, seconds: float) -> None:
        raise KeyboardInterrupt


def _simulate_windows_lock(
    monkeypatch: pytest.MonkeyPatch,
    outcomes: Sequence[OSError | None],
    clock: _FakeClock,
    *,
    jitter: float = 0.0,
) -> list[tuple[int, int]]:
    """Script a simulated Windows ``msvcrt.locking`` and a fake clock.

    Each call raises the next scripted error — repeating the last outcome
    once the script runs out — or succeeds on ``None``, and records the
    ``(mode, length)`` pairs.
    """
    calls: list[tuple[int, int]] = []

    def locking(_descriptor: int, mode: int, length: int) -> None:
        calls.append((mode, length))
        outcome = outcomes[min(len(calls) - 1, len(outcomes) - 1)]
        if outcome is not None:
            raise outcome

    fake_msvcrt = SimpleNamespace(
        LK_LOCK=_LK_LOCK, LK_NBLCK=_LK_NBLCK, LK_UNLCK=_LK_UNLCK, locking=locking
    )
    monkeypatch.setattr(file_lock_module, "_is_windows", lambda: True)
    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)
    monkeypatch.setattr(file_lock_module, "time", clock, raising=False)
    monkeypatch.setattr(
        file_lock_module,
        "random",
        SimpleNamespace(uniform=lambda _low, _high: jitter),
        raising=False,
    )
    return calls


def test_windows_blocking_lock_is_taken_immediately_when_free(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: A simulated Windows where the lock is free.
    *Do*: Acquire it blocking.
    *Assert*: One non-blocking attempt, no sleep, no time passes.
    """
    # Prepare
    clock = _FakeClock()
    calls = _simulate_windows_lock(monkeypatch, [None], clock)

    # Do
    with (tmp_path / "registry").open("w+b") as file:
        acquire_file_lock(file, blocking=True)

    # Assert
    assert calls == [(_LK_NBLCK, 1)]
    assert clock.sleeps == []
    assert clock.now == 0.0


def test_windows_blocking_lock_retries_transient_contention(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: A simulated Windows where two attempts contend, then the
    lock frees.
    *Do*: Acquire it blocking.
    *Assert*: Three non-blocking attempts and two short sleeps, then success.
    """
    # Prepare
    clock = _FakeClock()
    held = PermissionError(errno.EACCES, "Permission denied")
    calls = _simulate_windows_lock(monkeypatch, [held, held, None], clock)

    # Do
    with (tmp_path / "registry").open("w+b") as file:
        acquire_file_lock(file, blocking=True)

    # Assert
    assert calls == [(_LK_NBLCK, 1)] * 3
    assert clock.sleeps == [0.025, 0.025]


def test_windows_blocking_lock_retries_far_more_often_than_once_a_second(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: A simulated Windows where the lock stays held for 0.3 s.
    *Do*: Acquire it blocking.
    *Assert*: Taken after 0.3 s of 25 ms retries, never sleeping a full
    second: LK_LOCK sleeps one second between attempts and gives up after
    ten, so a lock free after 0.3 s would still be waited on.
    """
    # Prepare
    clock = _FakeClock()
    held = PermissionError(errno.EACCES, "Permission denied")
    calls = _simulate_windows_lock(monkeypatch, [held] * 12 + [None], clock)

    # Do
    with (tmp_path / "registry").open("w+b") as file:
        acquire_file_lock(file, blocking=True)

    # Assert
    assert len(calls) == 13
    assert {mode for mode, _length in calls} == {_LK_NBLCK}
    assert clock.now == pytest.approx(0.3)
    assert max(clock.sleeps) <= 0.05


def test_windows_blocking_lock_gives_up_at_the_deadline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: A simulated Windows where the lock never frees.
    *Do*: Acquire it blocking.
    *Assert*: BlockingIOError once the ten-second budget is spent, after a
    bounded number of 25 ms retries — no busy loop, no indefinite wait — with
    the contention error chained.
    """
    # Prepare
    clock = _FakeClock()
    held = PermissionError(errno.EACCES, "Permission denied")
    calls = _simulate_windows_lock(monkeypatch, [held], clock)

    # Do
    with (tmp_path / "registry").open("w+b") as file:
        with pytest.raises(BlockingIOError) as raised:
            acquire_file_lock(file, blocking=True)

    # Assert
    assert 9.9 <= clock.now <= 10.05
    assert 400 <= len(calls) <= 500
    assert max(clock.sleeps) <= 0.05
    assert raised.value.__cause__ is held


def test_windows_blocking_lock_sleeps_with_jitter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: A simulated Windows where one attempt contends, and a
    jitter source returning 0.02 s.
    *Do*: Acquire it blocking.
    *Assert*: The retry sleep is the 25 ms interval plus the jitter, so
    waiters do not wake in lockstep.
    """
    # Prepare
    clock = _FakeClock()
    held = PermissionError(errno.EACCES, "Permission denied")
    _simulate_windows_lock(monkeypatch, [held, None], clock, jitter=0.02)

    # Do
    with (tmp_path / "registry").open("w+b") as file:
        acquire_file_lock(file, blocking=True)

    # Assert
    assert clock.sleeps == pytest.approx([0.045])


def test_windows_blocking_lock_retries_edeadlock_contention(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: A simulated Windows reporting EDEADLOCK (36), the errno
    LK_LOCK exhaustion reports, then freeing the lock.
    *Do*: Acquire it blocking.
    *Assert*: Retried like EACCES contention, then taken.
    """
    # Prepare
    clock = _FakeClock()
    held = OSError(36, "Resource deadlock avoided")
    calls = _simulate_windows_lock(monkeypatch, [held, None], clock)

    # Do
    with (tmp_path / "registry").open("w+b") as file:
        acquire_file_lock(file, blocking=True)

    # Assert
    assert calls == [(_LK_NBLCK, 1)] * 2
    assert clock.sleeps == [0.025]


def test_windows_blocking_lock_never_sleeps_past_the_deadline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: A simulated Windows where the lock never frees and the
    jitter (1 s) exceeds the budget remaining near the deadline.
    *Do*: Acquire it blocking.
    *Assert*: The last sleep is capped at the remaining budget, so the wait
    ends at the ten-second deadline, not past it.
    """
    # Prepare
    clock = _FakeClock()
    held = PermissionError(errno.EACCES, "Permission denied")
    _simulate_windows_lock(monkeypatch, [held], clock, jitter=1.0)

    # Do
    with (tmp_path / "registry").open("w+b") as file:
        with pytest.raises(BlockingIOError):
            acquire_file_lock(file, blocking=True)

    # Assert
    assert clock.now == pytest.approx(10.0)
    assert sum(clock.sleeps) == pytest.approx(10.0)
    assert 0.0 < clock.sleeps[-1] < 1.025


@pytest.mark.parametrize("error_errno", [errno.EBADF, errno.EINVAL])
def test_windows_blocking_lock_does_not_retry_unrelated_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, error_errno: int
) -> None:
    """*Prepare*: A simulated Windows failing with a non-contention error.
    *Do*: Acquire it blocking.
    *Assert*: BlockingIOError immediately — one attempt, no sleep — with the
    error chained: an invalid descriptor must not become a ten-second wait.
    """
    # Prepare
    clock = _FakeClock()
    error = OSError(error_errno, "not contention")
    calls = _simulate_windows_lock(monkeypatch, [error], clock)

    # Do
    with (tmp_path / "registry").open("w+b") as file:
        with pytest.raises(BlockingIOError) as raised:
            acquire_file_lock(file, blocking=True)

    # Assert
    assert calls == [(_LK_NBLCK, 1)]
    assert clock.sleeps == []
    assert raised.value.__cause__ is error


def test_windows_nonblocking_lock_makes_exactly_one_attempt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: A simulated Windows where the lock is held.
    *Do*: Acquire it non-blocking.
    *Assert*: Exactly one attempt and BlockingIOError — no retry, no sleep.
    """
    # Prepare
    clock = _FakeClock()
    held = PermissionError(errno.EACCES, "Permission denied")
    calls = _simulate_windows_lock(monkeypatch, [held, None], clock)

    # Do
    with (tmp_path / "registry").open("w+b") as file:
        with pytest.raises(BlockingIOError):
            acquire_file_lock(file)

    # Assert
    assert calls == [(_LK_NBLCK, 1)]
    assert clock.sleeps == []


def test_windows_blocking_lock_interrupted_leaves_no_lock_held(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: A simulated Windows where the first attempt contends and
    the retry sleep is interrupted.
    *Do*: Acquire blocking, then probe the lock again.
    *Assert*: The interruption propagates as-is, and a later attempt succeeds:
    a retry loop only holds the lock once an attempt succeeds, so an
    interrupted wait leaves nothing held.
    """
    # Prepare
    clock = _InterruptingClock()
    held = PermissionError(errno.EACCES, "Permission denied")
    calls = _simulate_windows_lock(monkeypatch, [held, None], clock)

    # Do
    with (tmp_path / "registry").open("w+b") as file:
        with pytest.raises(KeyboardInterrupt):
            acquire_file_lock(file, blocking=True)
        acquire_file_lock(file)

    # Assert
    assert calls == [(_LK_NBLCK, 1), (_LK_NBLCK, 1)]


def test_two_handles_cannot_hold_the_same_lock_simultaneously(tmp_path: Path) -> None:
    """*Prepare*: One lock file opened twice.
    *Do*: Take it blocking on the first handle, probe the second, release the
    first, probe the second again.
    *Assert*: The second handle is refused while the first holds the lock and
    takes it once released: the Windows retry loop keeps the same exclusive
    primitive, so mutual exclusion is unchanged on every platform.
    """
    # Prepare
    path = tmp_path / "registry"
    path.write_bytes(b"")

    # Do
    with path.open("a+b") as first, path.open("a+b") as second:
        acquire_file_lock(first, blocking=True)
        with pytest.raises(BlockingIOError):
            acquire_file_lock(second)
        release_file_lock(first)
        acquire_file_lock(second)
        release_file_lock(second)


def test_blocking_lock_takes_a_briefly_held_lock_well_under_a_second(
    tmp_path: Path,
) -> None:
    """*Prepare*: A lock file a background thread holds for ~150 ms through a
    first handle, releasing only once the main thread signals it is about to
    acquire.
    *Do*: Acquire it blocking from a second handle, timing the wait.
    *Assert*: Taken well under a second but only after a real wait, so the
    contention actually happened. On Windows the retry loop polls every
    25-50 ms and takes the lock as soon as the holder lets go, where the
    replaced LK_LOCK policy slept a full second between attempts and would
    have taken ~1 s, failing the upper bound; on POSIX the blocking flock
    wakes as soon as the holder releases. On native Windows CI this exercises
    the real msvcrt LK_NBLCK -> PermissionError(EACCES) -> retry path.
    """
    # Prepare
    path = tmp_path / "registry"
    path.write_bytes(b"")
    holder = path.open("a+b")
    acquire_file_lock(holder)
    main_is_acquiring = threading.Event()

    def release_soon() -> None:
        try:
            main_is_acquiring.wait(timeout=5)
            time.sleep(0.15)
            release_file_lock(holder)
        finally:
            # Closing the descriptor releases the OS lock on every platform,
            # so an unlock error cannot leave the main thread waiting forever.
            holder.close()

    releaser = threading.Thread(target=release_soon)
    releaser.start()
    probe = path.open("a+b")

    # Do
    waited = -1.0
    main_is_acquiring.set()
    started = time.monotonic()
    try:
        acquire_file_lock(probe, blocking=True)
        waited = time.monotonic() - started
    finally:
        releaser.join()
        probe.close()
        holder.close()

    # Assert
    assert 0.1 <= waited < 0.8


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
