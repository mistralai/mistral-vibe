"""Keeping runs comparable: a load gate, staying awake, and one benchmark at a time.

- ``wait_for_load``: start only once the 1-minute load average is at most ``max_load``, waiting at
  most ``max_wait`` s; the run records the load either way.
- ``stay_awake``: on macOS, ``caffeinate`` for as long as this process lives (a sleeping machine
  stretches every phase and makes a run worthless).
- ``bench_lock``: a first-come, first-served queue in front of a lock directory, so benchmarks
  started by several people or agents on one machine never overlap. A waiter drops a ticket file
  and takes the lock when its ticket is the oldest one whose process is alive.
"""

from __future__ import annotations

from collections.abc import Iterator
import contextlib
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

ANNOUNCE_EVERY_S = 120.0
STALE_WITHOUT_PID_S = 60.0
DEFAULT_LOCK = Path.home() / ".cache" / "vibe-perf" / "lock"


@dataclass(frozen=True)
class Gate:
    passed: bool
    waited_s: float
    load: float


def load1() -> float:
    return os.getloadavg()[0]


def wait_for_load(max_load: float, max_wait: float, *, log: bool = True) -> Gate:
    start = time.monotonic()
    while True:
        load = load1()
        waited = time.monotonic() - start
        if load <= max_load:
            return Gate(True, waited, load)
        if waited >= max_wait:
            return Gate(False, waited, load)
        if log and int(waited) % ANNOUNCE_EVERY_S < 10:  # noqa: PLR2004 - one poll period
            print(
                f"load {load:.1f} > {max_load}: waiting ({waited:.0f} s)",
                file=sys.stderr,
            )
        time.sleep(10)


def stay_awake() -> subprocess.Popen[bytes] | None:
    if sys.platform != "darwin" or shutil.which("caffeinate") is None:
        return None
    return subprocess.Popen(["caffeinate", "-dims", "-w", str(os.getpid())])


def _started(pid: int) -> str:
    """The process's start time as ``ps`` prints it, or "" when it is gone."""
    out = subprocess.run(
        ["ps", "-o", "lstart=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=False,
    )
    return out.stdout.strip()


def _owner() -> str:
    return f"{os.getpid()} {_started(os.getpid())}"


def _alive(owner: str) -> bool:
    """Whether the process an owner record names still runs (a reused pid does not count)."""
    pid, _, started = owner.strip().partition(" ")
    if not pid.isdigit():
        return False
    now = _started(int(pid))
    return bool(now) and (not started or now == started)


@contextlib.contextmanager
def bench_lock(
    label: str, lock: Path = DEFAULT_LOCK, *, poll: float = 15.0
) -> Iterator[None]:
    queue = lock.parent / f"{lock.name}.queue"
    queue.mkdir(parents=True, exist_ok=True)
    ticket = queue / f"{time.time_ns()}-{os.getpid()}-{label}"
    ticket.write_text(_owner())
    announced = 0.0
    try:
        while True:
            for entry in queue.iterdir():
                with contextlib.suppress(OSError):
                    if entry != ticket and not _alive(entry.read_text()):
                        entry.unlink(missing_ok=True)
            first = min((e.name for e in queue.iterdir()), default=None)
            holder = lock / "pid"
            with contextlib.suppress(ValueError, OSError):
                if holder.exists():
                    if not _alive(holder.read_text()):
                        shutil.rmtree(lock, ignore_errors=True)
                elif (
                    lock.exists()
                    and time.time() - lock.stat().st_mtime > STALE_WITHOUT_PID_S
                ):
                    # its holder died between creating the lock and recording its pid
                    shutil.rmtree(lock, ignore_errors=True)
            if first == ticket.name:
                try:
                    lock.mkdir()
                except FileExistsError:
                    pass
                else:
                    (lock / "pid").write_text(_owner())
                    (lock / "label").write_text(label)
                    break
            if time.monotonic() - announced > ANNOUNCE_EVERY_S:
                held = (
                    (lock / "label").read_text() if (lock / "label").exists() else "?"
                )
                print(
                    f"waiting for the bench lock {lock} (held by {held})",
                    file=sys.stderr,
                )
                announced = time.monotonic()
            time.sleep(poll)
    finally:
        ticket.unlink(missing_ok=True)
    try:
        yield
    finally:
        shutil.rmtree(lock, ignore_errors=True)
